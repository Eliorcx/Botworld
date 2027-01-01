import asyncio
from contextvars import ContextVar
import hashlib
import secrets
import logging
from io import BytesIO
import os
import re
from sqlalchemy import inspect as sa_inspect
import uuid
from types import SimpleNamespace
from datetime import timedelta, timezone
from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update, WebAppInfo
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters
from telegram.error import Forbidden, InvalidToken
from app import app as flask_app, db, User, CreatedBot, BotConfiguration, SupportMessage, Appeal, InboxMessage, BotUser, BotAdmin, AdminActionLog, BotWithdrawal, ReferralSecurityRecord, GiftCode, GiftCodeRedemption, BotTaskCompletion, MiniAppVerificationSession, MINI_APP_URL, generate_special_id, encrypt_token, decrypt_token, telegram_request, utcnow

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("botworld.creator")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Runtime registry and lock for child bots created through BOT WORLD.
MANAGED_BOTS = {}
MANAGED_BOTS_LOCK = asyncio.Lock()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
CHANNELS = [
    ("Developer Updates", "@Elior_updates", "https://t.me/Elior_updates"),
    ("BOT WORLD Official Channel", "@botworld_official", "https://t.me/botworld_official"),
    ("Vertex Sponsor", "@Vertex_official_ch", "https://t.me/Vertex_official_ch"),
]
MAIN_MENU = [
    ["👤 My Account", "🤖 Create Bot"],
    ["📂 My Bots", "⭐ Premium"],
    ["📊 Statistics", "💬 Support"],
    ["📢 Promotion"],
]
ADMIN_MENU = [
    ["🟢 Start BOT WORLD", "🔴 Stop BOT WORLD"],
    ["🔎 Search User", "✉️ Message User"],
    ["💎 Activate Premium", "📋 Premium Users"],
    ["➖ Disable Premium", "🚫 Ban User"],
    ["♻️ Unban User", "📢 Broadcast"],
    ["📥 Inbox"],
    ["⬅️ Main Menu"],
]
CANCEL_WORDS = {"cancel", "❌ cancel", "⬅️ main menu", "main menu"}

def main_kb():
    return ReplyKeyboardMarkup(MAIN_MENU, resize_keyboard=True, is_persistent=True)

def admin_kb():
    return ReplyKeyboardMarkup(ADMIN_MENU, resize_keyboard=True, is_persistent=True)

def is_owner(uid):
    return bool(OWNER_ID) and str(uid) == OWNER_ID

def clear_flow(context):
    for key in ("state", "target_user_id", "message_user_target_id", "message_user_target_name",
                "pending_admin_message", "broadcast_audience", "support_target_id", "inbox_reply_id",
                "earning_gift_code", "earning_gift_max_uses"):
        context.user_data.pop(key, None)

def appeal_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📝 Request an Appeal", callback_data="appeal:start")
    ]])

def banned_notice(reason=None):
    reason_text = (reason or "No reason was provided.").strip()
    return f"🚫 YOUR BOT WORLD ACCOUNT HAS BEEN BANNED\n\nReason: {reason_text}\n\nKindly request an appeal if you believe this is a mistake."

async def send_banned_notice(message, reason=None):
    await message.reply_text("🚫 Your BOT WORLD account is banned. The main menu and all BOT WORLD features are unavailable.", reply_markup=ReplyKeyboardRemove())
    await message.reply_text(banned_notice(reason), reply_markup=appeal_markup())

async def enforce_ban_for_every_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Block every update from banned non-owner accounts except submitting an appeal."""
    user = update.effective_user
    if not user or is_owner(user.id):
        return
    if context.application.bot_data.get("platform_stopped", False):
        query = update.callback_query
        message = update.effective_message
        if query:
            await query.answer("BOT WORLD is temporarily stopped by its owner.", show_alert=True)
        elif message:
            await message.reply_text("⛔ BOT WORLD is temporarily stopped. Please try again later.")
        raise ApplicationHandlerStop
    with flask_app.app_context():
        record = User.query.filter_by(telegram_id=int(user.id)).first()
        banned = bool(record and record.banned)
        reason = record.ban_reason if record else None
    if not banned:
        return

    # The sole permitted interaction for a banned account is opening the appeal
    # flow and then submitting its appeal text.
    query = update.callback_query
    if query and (query.data or "") == "appeal:start":
        return
    message = update.effective_message
    text = (message.text or "").strip() if message else ""
    is_appeal_submission = (
        bool(message)
        and context.user_data.get("state") == "appeal_message"
        and bool(text)
        and text not in sum(MAIN_MENU, [])
        and text.lower() not in CANCEL_WORDS
        and not text.startswith("/")
    )
    if is_appeal_submission:
        return

    clear_flow(context)
    if query:
        try:
            await query.answer("Your account is banned. Only appeals are allowed.", show_alert=True)
        except Exception:
            log.exception("Could not show banned-account alert")
        if query.message:
            await send_banned_notice(query.message, reason)
    elif message:
        await send_banned_notice(message, reason)
    raise ApplicationHandlerStop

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
            log.warning("Membership verification failed for %s: %s", channel, exc)
            return False
    return True

async def join_prompt(target):
    rows = [[InlineKeyboardButton("Join " + name, url=url)] for name, _, url in CHANNELS]
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="join:verify")])
    message = "👋 Welcome to BOT WORLD!\n\nPlease join both required channels, then press I've Joined."
    await target.reply_text(message, reply_markup=InlineKeyboardMarkup(rows))

async def main_menu(target):
    await target.reply_text("🌍 WELCOME TO BOT WORLD!\n\nCreate and manage your own Telegram bots from one place.\n\nSelect an option below.", reply_markup=main_kb())

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_flow(context)
    if not update.effective_user:
        return
    with flask_app.app_context():
        user, created = get_user(update.effective_user)
        banned = user.banned
        reason = user.ban_reason
    if banned:
        await send_banned_notice(update.effective_message, reason)
        return
    if created:
        await update.effective_message.reply_text("Welcome to BOT WORLD! Your account has been registered.\n\nPlease send /start again to continue.", reply_markup=ReplyKeyboardRemove())
        return
    if not await membership_ok(context.bot, update.effective_user.id):
        await join_prompt(update.effective_message)
        return
    await main_menu(update.effective_message)

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_flow(context)
    if not update.effective_user:
        return
    if not is_owner(update.effective_user.id):
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=update.effective_user.id).first()
            if user and user.banned:
                await send_banned_notice(update.effective_message, user.ban_reason)
                return
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return
    await update.effective_message.reply_text(
        "👑 BOT WORLD ADMIN PANEL\n\nChoose an action below.",
        reply_markup=admin_kb()
    )

def find_user(term):
    value = term.strip()
    username = value.lstrip("@")
    return User.query.filter(
        (User.special_id == value.upper()) |
        (User.telegram_id.cast(db.String) == username) |
        (db.func.lower(User.username) == username.lower())
    ).first()

def user_details(target, number=1):
    total = CreatedBot.query.filter_by(owner_id=target.id).count()
    active = CreatedBot.query.filter_by(owner_id=target.id, deleted=False, active=True).count()
    expiry = target.premium_until
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    expiry_text = expiry.strftime("%d %B %Y, %I:%M:%S %p UTC") if expiry else "Not applicable"
    return (
        f"{number}. 👤 USER DETAILS\n\n"
        f"Name: {target.first_name or 'Unknown'}\n"
        f"Username: @{target.username}" if target.username else
        f"{number}. 👤 USER DETAILS\n\nName: {target.first_name or 'Unknown'}\nUsername: Not set"
    ) + (
        f"\n\nSpecial User ID: {target.special_id}\nTelegram ID: {target.telegram_id}\n"
        f"Total Bots: {total}\nActive Bots: {active}\n"
        f"Plan: {'Premium' if target.is_premium else 'Free'}\n"
        f"Premium Expiry: {expiry_text}\nStatus: {'Banned' if target.banned else 'Active'}"
    )

def parse_duration(value):
    match = re.fullmatch(r"\s*(\d+)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w|months?)\s*", value.lower())
    if not match:
        return None
    amount, unit = int(match.group(1)), match.group(2)
    if amount < 1 or amount > 315360000:
        return None
    if unit in ("s", "sec", "secs", "second", "seconds"):
        return timedelta(seconds=amount)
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

async def countdown_message(bot, chat_id, message_id, expiry, duration_label):
    try:
        while True:
            remaining = max(0, int((expiry - utcnow()).total_seconds()))
            if remaining <= 0:
                await bot.edit_message_text("⏰ PREMIUM EXPIRED\n\nThis Premium membership has expired.", chat_id=chat_id, message_id=message_id)
                return
            label = remaining_label(expiry)
            try:
                await bot.edit_message_text(
                    f"💎 PREMIUM ACTIVATED SUCCESSFULLY\n\nPremium is active for the selected user.\nDuration: {duration_label}\nExpiry time: {context_duration(expiry)}\n\n⏳ Expires in: {label}",
                    chat_id=chat_id, message_id=message_id)
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    log.debug("Countdown update: %s", exc)
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        log.info("Premium countdown cancelled: chat=%s message=%s", chat_id, message_id)
        raise
    except Exception:
        log.exception("Premium countdown stopped")

def context_duration(expiry):
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry.astimezone(timezone(timedelta(hours=1))).strftime("%d %B %Y, %I:%M:%S %p WAT")

def remaining_label(expiry):
    remaining = max(0, int((expiry - utcnow()).total_seconds()))
    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    if days:
        return f"{days} days, {hours} hours, {minutes} minutes and {seconds} seconds"
    if hours:
        return f"{hours} hours, {minutes} minutes and {seconds} seconds"
    if minutes:
        return f"{minutes} minutes and {seconds} seconds"
    return f"{seconds} seconds"

async def begin_action(update, context, action):
    clear_flow(context)
    prompts = {
        "🔎 Search User": ("search_user", "Enter Telegram ID, Special User ID, or username."),
        "✉️ Message User": ("message_user_target", "Enter the recipient's Telegram ID, Special User ID, or username."),
        "💎 Activate Premium": ("premium_user", "Enter the user's Special User ID, Telegram ID, or username."),
        "➖ Disable Premium": ("disable_premium", "Enter the user's ID, Special User ID, or username."),
        "🚫 Ban User": ("ban_user", "Enter the user's ID, Special User ID, or username."),
        "♻️ Unban User": ("unban_user", "Enter the user's ID, Special User ID, or username."),
        "📢 Broadcast": ("broadcast_audience", "Where should this broadcast go?"),
    }
    if action not in prompts:
        return
    context.user_data["state"], prompt = prompts[action]
    if action == "📢 Broadcast":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("Created-bot owners", callback_data="broadcast:owners")],
            [InlineKeyboardButton("All BOT WORLD users", callback_data="broadcast:all")],
            [InlineKeyboardButton("Both", callback_data="broadcast:both")],
        ])
        await update.effective_message.reply_text(prompt, reply_markup=kb)
    else:
        await update.effective_message.reply_text(prompt, reply_markup=admin_kb())

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    log.info("Callback received: user=%s data=%s", uid, data[:80])
    try:
        await q.answer()
    except Exception:
        log.exception("Could not acknowledge callback")
    if not is_owner(uid):
        with flask_app.app_context():
            banned_user = User.query.filter_by(telegram_id=uid).first()
            is_banned = bool(banned_user and banned_user.banned)
            ban_reason = banned_user.ban_reason if banned_user else None
        if is_banned and data != "appeal:start":
            clear_flow(context)
            await send_banned_notice(q.message, ban_reason)
            return
    if data.startswith("bot:"):
        parts = data.split(":")
        if len(parts) == 3 and parts[1] == "noop":
            return
        if len(parts) == 3 and parts[1] in ("delete", "confirm", "cancel") and parts[2].isdigit():
            bot_record_id = int(parts[2])
            with flask_app.app_context():
                owner = User.query.filter_by(telegram_id=uid).first()
                bot_record = db.session.get(CreatedBot, bot_record_id)
                authorized = bool(owner and bot_record and bot_record.owner_id == owner.id and not bot_record.deleted)
                bot_label = f"{bot_record.name} (@{bot_record.username})" if authorized else None
            if not authorized:
                await q.message.reply_text("This bot was not found in your account.")
                return
            if parts[1] == "delete":
                await q.message.reply_text(
                    f"🗑 Delete {bot_label}?\n\nThis removes it from your bot list and stops its connection.",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("Confirm Delete", callback_data=f"bot:confirm:{bot_record_id}"),
                        InlineKeyboardButton("Cancel", callback_data=f"bot:cancel:{bot_record_id}")
                    ]])
                )
                return
            if parts[1] == "cancel":
                await q.edit_message_text("Deletion cancelled.")
                return
            # Mark deleted first so a restart cannot relaunch it, then stop its poller.
            with flask_app.app_context():
                bot_record = db.session.get(CreatedBot, bot_record_id)
                if not bot_record or bot_record.owner_id != owner.id or bot_record.deleted:
                    await q.edit_message_text("This bot is no longer in your list.")
                    return
                bot_record.deleted = True
                bot_record.active = False
                db.session.commit()
            async with MANAGED_BOTS_LOCK:
                child = MANAGED_BOTS.pop(bot_record_id, None)
            if child:
                try:
                    if child.updater and child.updater.running:
                        await child.updater.stop()
                    if child.running:
                        await child.stop()
                    await child.shutdown()
                except Exception:
                    log.exception("Could not fully stop deleted created bot %s", bot_record_id)
            await q.edit_message_text(f"✅ {bot_label} was deleted from your bot list.")
            return
    if data.startswith("inbox:seen:") and is_owner(uid):
        try:
            item_id = int(data.rsplit(":", 1)[1])
        except (TypeError, ValueError):
            await q.message.reply_text("This support request could not be identified.")
            return
        with flask_app.app_context():
            item = db.session.get(InboxMessage, item_id)
            if not item or item.category != "support" or item.status != "active":
                valid = False
            else:
                support = SupportMessage.query.filter_by(
                    user_id=item.user_id, message=item.message
                ).order_by(SupportMessage.created_at.desc()).first()
                if support:
                    support.is_read = True
                valid = True
                db.session.commit()
        if not valid:
            await q.message.reply_text("This support request is no longer waiting for review.")
            return
        clear_flow(context)
        context.user_data["inbox_reply_id"] = item_id
        context.user_data["state"] = "inbox_reply"
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await q.message.reply_text("👁 Marked as seen. Type your reply to the user now.", reply_markup=admin_kb())
        return

    if data.startswith("inbox:") and is_owner(uid):
        parts = data.split(":")
        if len(parts) == 3 and parts[1] == "category" and parts[2] in ("appeals", "support", "responses"):
            await show_inbox_category(context.bot, q.message.chat_id, parts[2])
            return
        if len(parts) == 3 and parts[1] in ("reply", "ignore") and parts[2].isdigit():
            item_id = int(parts[2])
            if parts[1] == "ignore":
                with flask_app.app_context():
                    item = db.session.get(InboxMessage, item_id)
                    if item and item.status == "active":
                        item.status = "ignored"
                        item.handled_at = utcnow()
                        if item.category == "appeals":
                            appeal = Appeal.query.filter_by(user_id=item.user_id, message=item.message, status="open").first()
                            if appeal:
                                appeal.status = "ignored"
                        db.session.commit()
                        handled = True
                    else:
                        handled = False
                if handled:
                    await q.message.reply_text("⏭ Message ignored. Moving to the next queued message.")
                    await dispatch_next_inbox_item(context)
                else:
                    await q.message.reply_text("This inbox message is no longer the active queue item.")
            else:
                with flask_app.app_context():
                    item = db.session.get(InboxMessage, item_id)
                    if not item or item.status != "active":
                        category = None
                    else:
                        category = item.category
                if not category:
                    await q.message.reply_text("This inbox message is not the active queue item.")
                    return
                clear_flow(context)
                context.user_data["inbox_reply_id"] = item_id
                context.user_data["state"] = "inbox_reply"
                await q.message.reply_text("↩️ Type your reply. It will be sent to the user, then the next queued message will appear.", reply_markup=admin_kb())
            return
    if data == "join:verify":
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=uid).first()
            if not user or user.banned:
                await q.edit_message_text("Your account is unavailable.")
                return
        if await membership_ok(context.bot, uid):
            await q.edit_message_text("Membership verified. Send /start to open BOT WORLD.")
        else:
            await q.message.reply_text("Kindly join all channels first.")
        return
    if data.startswith("broadcast:") and is_owner(uid):
        audience = data.split(":", 1)[1]
        context.user_data["broadcast_audience"] = audience
        context.user_data["state"] = "broadcast_message"
        await q.edit_message_text("Now send the broadcast message.")
        return
    if data.startswith("userreply:") and not is_owner(uid):
        try:
            expected_owner = int(OWNER_ID)
            requested_owner = int(data.split(":", 1)[1])
        except (TypeError, ValueError, IndexError):
            await q.message.reply_text("This reply button is invalid. Please contact BOT WORLD support.")
            return
        if requested_owner != expected_owner:
            await q.message.reply_text("This reply button is not valid for this conversation.")
            return
        clear_flow(context)
        context.user_data["state"] = "user_reply"
        await q.message.reply_text("↩️ Type your reply to the BOT WORLD admin.")
        log.info("User reply flow started: user=%s", uid)
        return
    if data.startswith("premium:count"):
        with flask_app.app_context():
            premium_total = sum(1 for user in User.query.all() if user.is_premium)
        await q.message.reply_text(f"💎 Active Premium Users: {premium_total}")
        return
    if data.startswith("adminreply:"):
        if not is_owner(uid):
            await q.message.reply_text("You are not authorized to reply to this message.")
            return
        try:
            target_id = int(data.split(":", 1)[1])
            if target_id <= 0:
                raise ValueError("invalid recipient")
        except (ValueError, IndexError):
            await q.message.reply_text("This reply button is invalid. Please ask the user to send the message again.")
            return
        clear_flow(context)
        context.user_data["support_target_id"] = target_id
        context.user_data["state"] = "admin_reply"
        await q.message.reply_text("↩️ Send your reply to this user.", reply_markup=admin_kb())
        log.info("Admin reply flow started: owner=%s target=%s", uid, target_id)
        return
    if data == "appeal:start":
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=uid).first()
            if not user or not user.banned:
                await q.message.reply_text("This appeal option is not available.")
                return
            open_appeal = Appeal.query.filter_by(user_id=user.id, status="open").first()
            if open_appeal:
                await q.message.reply_text("You already have an ongoing appeal.")
                return
        context.user_data["state"] = "appeal_message"
        await q.message.reply_text("📝 Please enter your appeal message. Your account remains restricted while the appeal is reviewed.")
        log.info("Appeal flow started: user=%s", uid)
        return

async def send_support_to_owner(context, user, message, label="SUPPORT MESSAGE"):
    if not OWNER_ID:
        raise RuntimeError("OWNER_TELEGRAM_ID is missing from the hosting environment.")
    try:
        owner_chat_id = int(OWNER_ID)
    except (TypeError, ValueError):
        raise RuntimeError("OWNER_TELEGRAM_ID must be the owner's numeric Telegram ID.")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("↩️ Reply to user", callback_data=f"adminreply:{int(user.telegram_id)}")
    ]])
    sent = await context.bot.send_message(
        chat_id=owner_chat_id,
        text=f"💬 {label}\n\nFrom: {user.first_name or 'User'}\nUsername: @{user.username or 'Not set'}\nSpecial ID: {user.special_id}\nTelegram ID: {user.telegram_id}\n\n{message}",
        reply_markup=markup
    )
    log.info("%s delivered to owner: user=%s owner_message=%s", label, user.telegram_id, sent.message_id)
    return True

async def notify_owner_of_inbox_item(context, item_id=None):
    """Present only the oldest pending inbox item; all others stay queued."""
    await dispatch_next_inbox_item(context)


async def dispatch_next_inbox_item(context):
    if not OWNER_ID:
        log.error("Cannot notify owner: OWNER_TELEGRAM_ID is missing.")
        return
    try:
        with flask_app.app_context():
            # A single active row is the global queue lock across all categories.
            active = InboxMessage.query.filter_by(status="active").order_by(
                InboxMessage.created_at.asc(), InboxMessage.id.asc()
            ).first()
            if active:
                return
            item = InboxMessage.query.filter_by(status="open").order_by(
                InboxMessage.created_at.asc(), InboxMessage.id.asc()
            ).first()
            if not item:
                return
            item.status = "active"
            item_id = item.id
            db.session.commit()
        try:
            await show_inbox_item(context.bot, int(OWNER_ID), item_id)
        except Exception:
            with flask_app.app_context():
                failed_item = db.session.get(InboxMessage, item_id)
                if failed_item and failed_item.status == "active":
                    failed_item.status = "open"
                    db.session.commit()
            raise
    except Exception:
        log.exception("Could not deliver the next queued inbox item")


async def show_inbox_item(bot, chat_id, item_id):
    with flask_app.app_context():
        item = db.session.get(InboxMessage, item_id)
        if not item or item.status != "active":
            return
        user = db.session.get(User, item.user_id)
        snapshot = {
            "id": item.id, "category": item.category, "message": item.message,
            "created_at": item.created_at, "user_id": int(user.telegram_id) if user else None,
            "name": (user.first_name or "User") if user else "Unknown user",
            "username": user.username if user else None,
            "special_id": user.special_id if user else "Unknown"
        }
    labels = {"appeals": "BAN APPEAL", "support": "🔔 REVIEW NEEDED — SUPPORT", "responses": "USER RESPONSE"}
    stamp = snapshot["created_at"].strftime("%d %b %Y %H:%M UTC") if snapshot["created_at"] else "Time unavailable"
    body = (
        f"📥 {labels.get(snapshot['category'], 'INBOX MESSAGE')}\n\n"
        f"From: {snapshot['name']}\n"
        f"Username: @{snapshot['username'] or 'Not set'}\n"
        f"Special User ID: {snapshot['special_id']}\n"
        f"Telegram ID: {snapshot['user_id']}\n"
        f"Received: {stamp}\n\n"
        f"{snapshot['message']}"
    )
    if snapshot["category"] == "support":
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("👁 Seen", callback_data=f"inbox:seen:{snapshot['id']}")
        ]])
    else:
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ Reply", callback_data=f"inbox:reply:{snapshot['id']}"),
            InlineKeyboardButton("⏭ Ignore", callback_data=f"inbox:ignore:{snapshot['id']}")
        ]])
    await bot.send_message(chat_id, body[:4000], reply_markup=keyboard)


async def show_inbox_category(bot, chat_id, category):
    labels = {"appeals": "BAN APPEAL", "support": "SUPPORT", "responses": "USER RESPONSE"}
    with flask_app.app_context():
        active = InboxMessage.query.filter_by(status="active").first()
        pending = InboxMessage.query.filter_by(category=category, status="open").count()
        active_category = active.category if active else None
    if active:
        if active_category == category:
            await bot.send_message(
                chat_id,
                f"⏳ The current {labels[category].lower()} item has already been sent to you. "
                "Reply to it or press Ignore to receive the next queued message."
            )
        else:
            await bot.send_message(
                chat_id,
                f"⏳ The inbox is processing {labels.get(active_category, 'another message').lower()} first. "
                f"Your {labels[category].lower()} messages remain safely queued."
            )
        return
    if pending:
        # Keep one active item globally, while preserving FIFO order across
        # appeals, support messages, and user responses.
        with flask_app.app_context():
            next_item = InboxMessage.query.filter_by(status="open").order_by(
                InboxMessage.created_at.asc(), InboxMessage.id.asc()
            ).first()
            if next_item:
                next_item.status = "active"
                next_id = next_item.id
                db.session.commit()
            else:
                next_id = None
        if next_id:
            await show_inbox_item(bot, chat_id, next_id)
        else:
            await bot.send_message(chat_id, "There are no pending messages in the queue.")
        return
    await bot.send_message(chat_id, f"✅ No pending {labels[category].lower()} messages.")

async def inbox_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("You are not authorized to use this command.")
        return
    with flask_app.app_context():
        # Bring pending messages from the earlier inbox implementation into
        # the new queues once, without duplicating already queued records.
        for legacy in SupportMessage.query.filter_by(is_read=False).all():
            exists = InboxMessage.query.filter_by(
                user_id=legacy.user_id, category="support", message=legacy.message
            ).first()
            if not exists:
                db.session.add(InboxMessage(
                    user_id=legacy.user_id, category="support",
                    message=legacy.message, status="open",
                    created_at=legacy.created_at
                ))
        for legacy in Appeal.query.filter_by(status="open").all():
            exists = InboxMessage.query.filter_by(
                user_id=legacy.user_id, category="appeals", message=legacy.message
            ).first()
            if not exists:
                db.session.add(InboxMessage(
                    user_id=legacy.user_id, category="appeals",
                    message=legacy.message, status="open",
                    created_at=legacy.created_at
                ))
        db.session.commit()
        counts = {
            "appeals": InboxMessage.query.filter(InboxMessage.category == "appeals", InboxMessage.status.in_(( "open", "active" ))).count(),
            "support": InboxMessage.query.filter(InboxMessage.category == "support", InboxMessage.status.in_(( "open", "active" ))).count(),
            "responses": InboxMessage.query.filter(InboxMessage.category == "responses", InboxMessage.status.in_(( "open", "active" ))).count()
        }
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⚖️ Ban Appeals ({counts['appeals']})", callback_data="inbox:category:appeals")],
        [InlineKeyboardButton(f"💬 Support ({counts['support']})", callback_data="inbox:category:support")],
        [InlineKeyboardButton(f"↩️ User Responses ({counts['responses']})", callback_data="inbox:category:responses")]
    ])
    await update.effective_message.reply_text("📥 BOT WORLD INBOX\n\nChoose a queue. Each message is handled one at a time.", reply_markup=keyboard)

def botworld_support_answer(message):
    """Comprehensive local BOT WORLD guide. General product questions are answered here; only personal cases needing owner action are escalated."""
    q = re.sub(r"[^a-z0-9@+']+", " ", (message or "").lower()).strip()
    if not q:
        return "Please type your BOT WORLD question so I can guide you."

    words = set(q.split())
    if words.intersection({"hello", "hi", "hey", "hii", "heyy", "hola", "greetings"}):
        return "Hello! 👋 Welcome to BOT WORLD Support. I can guide you through the platform, your created bots, menus, settings, and features. What would you like to know?"
    if any(x in q for x in ("thank you", "thanks", "thank u", "thx", "appreciate it")):
        return "You're welcome! 😊 I'm here whenever you need help understanding BOT WORLD."
    if any(x in q for x in ("good morning", "good afternoon", "good evening", "how are you", "what's up", "whats up")):
        return "Hello! 😊 Welcome to BOT WORLD Support. Ask me anything about BOT WORLD or the bots created through it."
    if any(x in q for x in ("can you dm me", "dm me", "message me privately", "private message me")):
        return "I can't start a private conversation, but I can answer BOT WORLD questions right here in this Support chat."

    # Escalate only a personal case that genuinely needs the platform owner.
    escalation_phrases = (
        "i was banned", "i am banned", "my account is banned", "ban appeal",
        "please unban me", "unban my account", "my account was blocked",
        "i paid", "i have paid", "i made payment", "payment not confirmed",
        "payment not reflected", "premium not activated", "premium wasn't activated",
        "premium was not activated", "i purchased premium", "i bought premium",
        "my withdrawal failed", "my withdrawal is missing", "withdrawal not received",
        "i didn't receive my withdrawal", "i did not receive my withdrawal",
        "my balance is wrong", "money is missing", "i need a refund",
        "my account was hacked", "someone stole my account", "please contact the owner",
        "i need the admin to review", "owner needs to review"
    )
    if any(term in q for term in escalation_phrases):
        return None

    # BOT WORLD identity questions deserve a direct, factual answer.
    identity_questions = (
        "who created you", "who made you", "who built you", "who developed you",
        "who is your creator", "who is your developer", "who is your owner",
        "who owns you", "who is behind you", "who founded botworld",
        "who founded bot world", "who created botworld", "who created bot world",
        "who made botworld", "who made bot world", "who is the founder",
        "who is the creator", "who is the developer"
    )
    if any(phrase in q for phrase in identity_questions):
        return (
            "👑 BOT WORLD was created and developed by Elior.\\n\\n"
            "For official BOT WORLD support, contact @Elior_plus."
        )

    # Basic identity and purpose questions must always be answered.
    if any(x in q for x in (
        "what is this bot for", "what is this bot", "what does this bot do",
        "what is botworld", "what is bot world", "about botworld", "about bot world",
        "purpose of this bot", "purpose of botworld", "what can i do here",
        "what can this bot do", "how does botworld work", "how does bot world work",
        "tell me about botworld", "introduce botworld", "explain botworld"
    )):
        return (
            "🌍 WHAT IS BOT WORLD?\n\n"
            "BOT WORLD is a platform that lets you create, connect, and manage your own Telegram bots from one central bot. "
            "You connect a bot using its BotFather token, then manage that bot and its users through the bot's own menu and /admin panel.\n\n"
            "With BOT WORLD you can manage created bots, configure user menus, required channels, tasks, bonuses, referrals, gift codes, withdrawals, statistics, support, and other available settings. "
            "Some advanced tools are Premium-only. Each created bot has its own users and configuration.\n\n"
            "Use Create Bot to connect a bot, My Bots to manage connected bots, Premium to learn about the upgraded plan, Statistics to view platform figures, and Support to ask questions."
        )

    if any(x in q for x in ("inline mode", "inline menu", "inline keyboard", "inline layout", "inline")):
        return (
            "🔘 INLINE MENU MODE\n\n"
            "Inline mode displays the account information inside the welcome/menu message, rather than using a separate Account button. "
            "The inline buttons include Invite, Tasks, Bonus, Gift Code, Withdraw, Support, Statistics, and Refresh. "
            "Refresh is part of the Inline keyboard. To change the style, open your created bot's /admin settings, choose the menu style, select Inline, then send /start to view the updated menu."
        )
    if any(x in q for x in ("keypad mode", "keypad menu", "reply keyboard", "keyboard mode", "keypad")):
        return (
            "⌨️ KEYPAD MENU MODE\n\n"
            "Keypad mode uses Telegram's regular reply-keyboard buttons. Account appears as a separate button in this mode. "
            "The available menu sections depend on the bot's configuration. Refresh is not a Keypad button; it belongs to Inline mode. "
            "Change the style in your created bot's /admin settings, choose Keypad, then send /start to view it."
        )
    if any(x in q for x in ("menu style", "change menu", "switch menu", "change from inline", "change from keypad")):
        return "⚙️ MENU STYLE\n\nCreated-bot owners can choose Inline or Keypad from the bot's /admin settings. After selecting a style, the bot confirms the change and asks you to send /start. Send /start to display the new menu. Inline embeds account details in the welcome text; Keypad has a separate Account button."

    if any(x in q for x in ("create bot", "make a bot", "connect bot", "new bot", "botfather", "add my bot")):
        return (
            "🤖 HOW TO CREATE OR CONNECT A BOT\n\n"
            "1. Open @BotFather and send /newbot if you have not created the bot yet.\n"
            "2. Choose its display name and a unique username ending in bot.\n"
            "3. Copy its API token from BotFather.\n"
            "4. Return to BOT WORLD, choose Create Bot, and paste the token.\n\n"
            "BOT WORLD validates the token and starts the connected bot. Keep the token private. If you are reconnecting a bot you previously deleted from My Bots, submit a valid token for that same bot; its saved configuration and user records are preserved."
        )
    if any(x in q for x in ("my bots", "manage bot", "delete bot", "remove bot", "disconnect bot", "reconnect bot", "restore bot")):
        return (
            "📂 MY BOTS\n\nOpen My Bots in BOT WORLD to view the bots connected to your account. From there you can manage or delete a bot. "
            "To reconnect a previously deleted bot, open Create Bot and submit a valid token for that same Telegram bot. BOT WORLD reuses the saved record and preserves its settings and user data. "
            "If BotFather revoked the old token, generate a new valid token for the same bot first."
        )
    if any(x in q for x in ("admin panel", "open admin", "bot admin", "admin settings", "owner panel", "manage settings")):
        return (
            "🛠 CREATED-BOT ADMIN PANEL\n\n"
            "The owner of a created bot opens that bot's management panel by sending /admin to the created bot. "
            "The panel contains the configuration options available to that owner and plan, such as menu style, channels, payment/withdrawal configuration, tasks, bonuses, and other bot settings. "
            "The central BOT WORLD /admin panel is different: it is reserved for the BOT WORLD platform owner."
        )
    if any(x in q for x in ("force join", "required channel", "join channel", "developer channel", "channel settings")):
        return (
            "📢 REQUIRED CHANNELS & FORCE JOIN\n\n"
            "A created-bot owner can configure channels users must join before using that bot. Users see the required channel links and use the I've Joined button for membership verification. "
            "The Developer Channel is part of the default join setup; Premium owners can remove it from their created bot's join requirements. "
            "Ordinary required channels are separate from Channel Security."
        )
    if "channel security" in q or "protected channel" in q:
        return (
            "🔐 CHANNEL SECURITY\n\n"
            "Channel Security is a Premium feature for protecting referral rewards. It monitors protected channels, including the Developer Channel when enabled, Force Join channels, and the configured Payment Channel. "
            "If a referred invitee leaves a protected channel, the referral reward is deducted once and that invitee is restricted until they rejoin all protected channels. When they rejoin, the reward can be restored. The lifetime deduction rule prevents repeated deductions."
        )
    if any(x in q for x in ("withdraw", "withdrawal", "payout", "payment channel", "auto approval")):
        return (
            "💸 WITHDRAWALS\n\n"
            "Users request withdrawals from the Withdraw section of a created bot and provide or select their payout account. The owner configures the Payment Channel and withdrawal settings in the created bot's admin settings. "
            "When Auto Approval is OFF and a Payment Channel is configured, the request is sent to that channel as PENDING. When Premium Auto Approval is ON, the owner receives Approve/Decline controls; the Payment Channel receives the final PAID or REJECTED receipt after the decision. "
            "The receipt can show the user ID, amount, fee, net payout, wallet, date, and configured Created By watermark."
        )
    if any(x in q for x in ("referral", "invite", "invite link", "referrer", "refer")):
        return (
            "👥 INVITES & REFERRALS\n\n"
            "The Invite section in a created bot gives each user a referral link to share. BOT WORLD tracks invited users and referral statistics. Reward amounts and eligibility depend on the created bot owner's settings. If Channel Security is enabled, protected-channel membership rules also apply to referral rewards."
        )
    if any(x in q for x in ("gift code", "redeem code", "redeem", "coupon")):
        return (
            "🎟 GIFT CODES\n\n"
            "Users open Gift Code in the created bot's menu and enter the code exactly as provided. A code must exist, be valid, and have remaining uses. The bot owner manages gift codes through the available admin controls."
        )
    if any(x in q for x in ("task", "complete task", "bonus", "reward")):
        return (
            "📋 TASKS & BONUSES\n\n"
            "Tasks and Bonus are sections in the created bot's user menu. They show the opportunities configured by that bot's owner. The owner controls the available tasks, requirements, approval, and reward settings; what users see depends on that configuration."
        )
    if any(x in q for x in ("statistics", "stats", "how many users", "total users")):
        return (
            "📊 STATISTICS\n\n"
            "BOT WORLD has platform statistics, and each created bot has its own statistics view. A created bot can show figures such as total users, invites, total withdrawn, and total paid. Premium owners can access customizable statistics. The displayed figures relate to the relevant platform or bot."
        )
    if any(x in q for x in ("special id", "user id", "telegram id", "my account", "account details", "account button")):
        return (
            "👤 ACCOUNT DETAILS\n\n"
            "In the central BOT WORLD menu, choose My Account to view your Special User ID, Telegram ID, plan, and Premium expiry. In a created bot's Keypad layout, Account is a separate button. In Inline layout, account details are included in the welcome/menu text instead."
        )
    if any(x in q for x in ("premium", "upgrade", "subscription", "benefits", "should i buy")):
        return (
            "💎 BOT WORLD PREMIUM\n\n"
            "Premium unlocks expanded bot creation and advanced configuration, removes the BOT WORLD watermark, offers customizable statistics, and unlocks Premium tools such as Channel Security and Auto Approval. "
            "Premium owners can also remove the Developer Channel from their created bots' join requirements. Some limits and features depend on the current plan. Contact @Elior_plus for purchase and activation information."
        )
    if any(x in q for x in ("support", "contact admin", "contact support", "help me", "what can you help")):
        return (
            "💬 BOT WORLD SUPPORT\n\n"
            "I can explain how BOT WORLD works and guide you through creating and reconnecting bots, Inline and Keypad menus, /admin settings, channels, Premium, referrals, gift codes, tasks, bonuses, withdrawals, statistics, and other platform features. "
            "Ask your question in plain language and I'll guide you."
        )

    # Never escalate an ordinary or unfamiliar product question. Give a useful
    # platform overview and invite a narrower question instead.
    return (
        "🌍 BOT WORLD GUIDE\n\n"
        "BOT WORLD lets you create and manage Telegram bots from one place. Each connected bot has its own users, menu, /admin settings, and configuration. "
        "You can ask me about creating or reconnecting bots, Inline or Keypad mode, Account details, Premium, Force Join and required channels, Channel Security, referrals, tasks, bonuses, gift codes, withdrawals, payment settings, statistics, or bot management.\n\n"
        "Tell me which feature you mean, or describe what you are trying to do, and I'll explain the steps."
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    text = (update.effective_message.text or "").strip()
    uid = update.effective_user.id
    if not text:
        return

    if not is_owner(uid):
        with flask_app.app_context():
            current_user = User.query.filter_by(telegram_id=uid).first()
            is_banned = bool(current_user and current_user.banned)
            current_reason = current_user.ban_reason if current_user else None
        if is_banned and (
            context.user_data.get("state") != "appeal_message"
            or text in sum(MAIN_MENU, [])
            or text.lower() in CANCEL_WORDS
            or text.lower() == "/cancel"
        ):
            clear_flow(context)
            await send_banned_notice(update.effective_message, current_reason)
            return

    if is_owner(uid) and text in sum(ADMIN_MENU, []):
        clear_flow(context)
        if text == "🟢 Start BOT WORLD":
            context.application.bot_data["platform_stopped"] = False
            await update.effective_message.reply_text("✅ BOT WORLD has been started. User access is enabled.", reply_markup=admin_kb())
            return
        if text == "🔴 Stop BOT WORLD":
            context.application.bot_data["platform_stopped"] = True
            await update.effective_message.reply_text("⛔ BOT WORLD has been stopped. User access is disabled until you press Start.", reply_markup=admin_kb())
            return
        if text == "⬅️ Main Menu":
            await update.effective_message.reply_text("BOT WORLD main menu.", reply_markup=main_kb())
            return
        if text == "📥 Inbox":
            await inbox_command(update, context)
            return
        if text == "📋 Premium Users":
            with flask_app.app_context():
                users = User.query.all()
                rows = []
                for index, user in enumerate([u for u in users if u.is_premium], 1):
                    rows.append(user_details(user, index))
            if not rows:
                rows = ["No active Premium users."]
            for start in range(0, len(rows), 10):
                await update.effective_message.reply_text("💎 PREMIUM USERS\n\n" + "\n\n────────────\n\n".join(rows[start:start+10]), reply_markup=admin_kb())
            return
        await begin_action(update, context, text)
        return

    if text in sum(MAIN_MENU, []):
        clear_flow(context)
    state = context.user_data.get("state")
    if not state:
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
                    expiry_text = expiry.strftime("%d %B %Y, %I:%M:%S %p UTC") if expiry else "Not applicable"
                    await update.effective_message.reply_text(
                        f"👤 MY ACCOUNT\n\n┌────────────────────┐\n"
                        f"🆔 Special User ID\n{user.special_id}\n\n"
                        f"📱 Telegram ID\n{user.telegram_id}\n"
                        f"└────────────────────┘\n\n"
                        f"💳 Plan: {'💎 Premium' if user.is_premium else '🆓 Free'}\n"
                        f"⏰ Premium Expiry: {expiry_text}",
                        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📋 Copy Special User ID", copy_text=CopyTextButton(text=user.special_id))]]))
            elif text == "🤖 Create Bot":
                context.user_data["state"] = "connect_token"
                await update.effective_message.reply_text(
                    "🤖 HOW TO CREATE AND CONNECT YOUR BOT\n\n"
                    "1. Open @BotFather on Telegram.\n"
                    "2. Press Start, then send /newbot.\n"
                    "3. Enter a display name for your bot.\n"
                    "4. Choose a unique username ending in bot (for example, MyExampleBot).\n"
                    "5. BotFather will generate an API token. Copy it and keep it private.\n"
                    "6. Return to this BOT WORLD chat and paste the token here.\n\n"
                    "BOT WORLD will validate the token and connect your bot.\n\n"
                    "Send /cancel to close this step.", reply_markup=main_kb())
            elif text == "📂 My Bots":
                with flask_app.app_context():
                    user = User.query.filter_by(telegram_id=uid).first()
                    bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).order_by(CreatedBot.created_at.desc()).all() if user else []
                    bot_rows = [
                        [
                            InlineKeyboardButton(
                                f"🤖 {str(bot.name)[:30]} (@{str(bot.username)[:20]})",
                                url=f"https://t.me/{str(bot.username).lstrip('@')}"
                            ),
                            InlineKeyboardButton("🗑 Delete", callback_data=f"bot:delete:{bot.id}")
                        ]
                        for bot in bots
                    ]
                    bot_count = len(bots)
                if not bot_rows:
                    await update.effective_message.reply_text("You have no connected bots.", reply_markup=main_kb())
                else:
                    await update.effective_message.reply_text(
                        f"🤖 YOUR BOTS ({bot_count})\n\nSelect a bot's Delete button to remove it.",
                        reply_markup=InlineKeyboardMarkup(bot_rows)
                    )
            elif text == "⭐ Premium":
                await update.effective_message.reply_text(
                    "⭐ BOT WORLD PREMIUM\n\n"
                    "✨ Unlimited bot creation\n🚫 No BOT WORLD watermark\n"
                    "📊 Customizable statistics\n🔓 No channel restrictions\n\n"
                    "Upgrade your BOT WORLD experience.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("💳 Purchase Premium", url="https://t.me/Elior_plus")]]))
            elif text == "📊 Statistics":
                with flask_app.app_context():
                    total_users = User.query.count()
                    total_created = CreatedBot.query.count()
                    total_deleted = CreatedBot.query.filter_by(deleted=True).count()
                    total_premium = sum(1 for u in User.query.all() if u.is_premium)
                await update.effective_message.reply_text(
                    f"📊 BOT WORLD STATISTICS\n\n👥 Total Users: {total_users}\n"
                    f"🤖 Total Bots Created: {total_created}\n🗑 Total Bots Deleted: {total_deleted}\n"
                    f"💎 Active Premium Users: {total_premium}\n\n👤 Created by Elior", reply_markup=main_kb())
            elif text == "💬 Support":
                context.user_data["state"] = "support_chat"
                await update.effective_message.reply_text("💬 BOT WORLD SUPPORT\n\nSend your question or describe what you need. I can help with BOT WORLD features; anything requiring the owner's attention will be sent for admin review.", reply_markup=main_kb())
            elif text == "📢 Promotion":
                await update.effective_message.reply_text("Coming Soon", reply_markup=main_kb())
        return

    if text.lower() in CANCEL_WORDS or text.lower() == "/cancel":
        clear_flow(context)
        await update.effective_message.reply_text("Session closed.", reply_markup=admin_kb() if is_owner(uid) else main_kb())
        return

    if state == "support_chat":
        answer = botworld_support_answer(text)
        if answer:
            await update.effective_message.reply_text(answer, reply_markup=main_kb())
            return
        try:
            with flask_app.app_context():
                user = User.query.filter_by(telegram_id=uid).first()
                if not user:
                    raise RuntimeError("Your BOT WORLD account could not be found. Send /start and try again.")
                db.session.add(SupportMessage(user_id=user.id, message=text))
                queued = InboxMessage(user_id=user.id, category="support", message=text, status="active")
                db.session.add(queued)
                db.session.commit()
                queued_id = queued.id
            # Support requests are delivered independently so one unanswered
            # report never blocks another user's request.
            await show_inbox_item(context.bot, int(OWNER_ID), queued_id)
            await update.effective_message.reply_text(
                "📩 Your message has been sent to our admin for review. We’ll get back to you as soon as possible.",
                reply_markup=main_kb()
            )
        except Exception:
            db.session.rollback()
            log.exception("Could not save support message from user %s", uid)
            await update.effective_message.reply_text("❌ Your message could not be sent. Please try again.", reply_markup=main_kb())
        return

    if state == "appeal_message":
        try:
            with flask_app.app_context():
                user = User.query.filter_by(telegram_id=uid).first()
                if not user or not user.banned:
                    clear_flow(context)
                    await update.effective_message.reply_text("This appeal is no longer available.")
                    return
                if Appeal.query.filter_by(user_id=user.id, status="open").first():
                    clear_flow(context)
                    await update.effective_message.reply_text("You already have an ongoing appeal.")
                    return
                db.session.add(Appeal(user_id=user.id, message=text, status="open"))
                queued = InboxMessage(user_id=user.id, category="appeals", message=text, status="open")
                db.session.add(queued)
                db.session.commit()
                queued_id = queued.id
            await notify_owner_of_inbox_item(context, queued_id)
            clear_flow(context)
            await update.effective_message.reply_text("✅ Your appeal has been added to the review queue.")
        except Exception:
            db.session.rollback()
            log.exception("Could not save appeal from user %s", uid)
            await update.effective_message.reply_text("❌ Your appeal could not be saved. Please try again.")
        return

    if state == "connect_token":
        clear_flow(context)
        if len(text) > 200 or not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", text):
            await update.effective_message.reply_text("That token format doesn't look valid. Open Create Bot and follow the numbered guide.", reply_markup=main_kb())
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
                telegram_bot_id = int(info["id"])
                existing = CreatedBot.query.filter_by(bot_id=telegram_bot_id).first()

                if existing:
                    # Reconnecting a previously deleted/stopped bot must reuse
                    # its original database record so its settings and users
                    # remain attached. Never allow another BOT WORLD account
                    # to take ownership of a bot.
                    if existing.owner_id != user.id:
                        raise ValueError("This bot is already connected to another BOT WORLD account.")

                    was_deleted = bool(existing.deleted)
                    existing.name = info.get("first_name", "Bot")
                    existing.username = info.get("username") or existing.username
                    existing.encrypted_token = encrypt_token(text)
                    existing.deleted = False
                    existing.active = True
                    item = existing

                    configuration = BotConfiguration.query.filter_by(bot_id=item.id).first()
                    if not configuration:
                        db.session.add(BotConfiguration(bot_id=item.id, settings={
                            "_bw_lifecycle": {
                                "created_with_premium": bool(user.is_premium),
                                "expired": False,
                                "backup": None
                            }
                        }))
                    connection_message = (
                        "Your previously deleted bot has been reconnected."
                        if was_deleted else "Your bot connection has been restored."
                    )
                else:
                    item = CreatedBot(
                        bot_id=telegram_bot_id,
                        name=info.get("first_name", "Bot"),
                        username=info["username"],
                        encrypted_token=encrypt_token(text),
                        owner_id=user.id,
                        active=True,
                        deleted=False
                    )
                    db.session.add(item)
                    db.session.flush()
                    db.session.add(BotConfiguration(bot_id=item.id, settings={
                        "_bw_lifecycle": {
                            "created_with_premium": bool(user.is_premium),
                            "expired": False,
                            "backup": None
                        }
                    }))
                    connection_message = "Bot connected successfully."

                db.session.commit()
                # Capture values before the Flask app context closes; item is
                # detached after teardown and must not be read below.
                connected_record_id = item.id
                connected_bot_name = item.name
                connected_bot_username = item.username
                connected_created_at = item.created_at or utcnow()
            except Exception as exc:
                db.session.rollback()
                await update.effective_message.reply_text(f"Could not connect this bot: {str(exc)[:180]}", reply_markup=main_kb())
                return
        try:
            await start_managed_bot(connected_record_id)
        except Exception as exc:
            with flask_app.app_context():
                failed_record = db.session.get(CreatedBot, connected_record_id)
                if failed_record:
                    failed_record.active = False
                    db.session.commit()
            await update.effective_message.reply_text(
                "❌ Your BotFather token is valid, but BOT WORLD could not start the bot's live connection.\n\n"
                f"Reason: {str(exc)[:180]}\n\n"
                "Your bot has been saved as stopped. Please check the hosting logs or try connecting again.",
                reply_markup=main_kb()
            )
            return

        created_at = connected_created_at or utcnow()
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        created_at_text = created_at.astimezone(timezone(timedelta(hours=1))).strftime("%d %B %Y, %I:%M:%S %p WAT")
        bot_link = f"https://t.me/{connected_bot_username}"
        success_message = (
            f"🎉 {connection_message}\n\n"
            f"🔗 Bot link: {bot_link}\n\n"
            f"🤖 Bot name: {connected_bot_name}\n\n"
            f"🕒 Creation time: {created_at_text}\n\n"
            "Kindly use /admin to open your bot.\n\n"
            "Thank you for using BOT WORLD!"
        )
        await update.effective_message.reply_text(success_message, reply_markup=main_kb(), disable_web_page_preview=True)
        return

    if state == "user_reply":
        try:
            with flask_app.app_context():
                user = User.query.filter_by(telegram_id=uid).first()
                if not user:
                    raise RuntimeError("Your BOT WORLD account could not be found. Send /start and try again.")
                queued = InboxMessage(user_id=user.id, category="responses", message=text, status="open")
                db.session.add(queued)
                db.session.commit()
                queued_id = queued.id
            await notify_owner_of_inbox_item(context, queued_id)
            clear_flow(context)
            await update.effective_message.reply_text(
                "✅ Your reply has been added to the BOT WORLD response queue.",
                reply_markup=main_kb())
        except Exception:
            db.session.rollback()
            log.exception("Could not queue user reply")
            await update.effective_message.reply_text(
                "❌ Your reply could not be saved. Please try again.",
                reply_markup=main_kb())
        return

    if not is_owner(uid):
        clear_flow(context)
        return

    if state in ("search_user", "message_user_target", "premium_user", "disable_premium", "ban_user", "unban_user"):
        with flask_app.app_context():
            target = find_user(text)
            if not target:
                await update.effective_message.reply_text("User not found. Try the Telegram ID, Special User ID, or username again.", reply_markup=admin_kb())
                return
            if state == "search_user":
                clear_flow(context)
                await update.effective_message.reply_text(user_details(target), reply_markup=admin_kb())
                return
            if state == "message_user_target":
                context.user_data["message_user_target_id"] = target.telegram_id
                context.user_data["message_user_target_name"] = target.first_name or target.username or target.special_id
                context.user_data["state"] = "message_user_content"
                await update.effective_message.reply_text(f"User found: {target.first_name} ({target.special_id})\nNow enter the message to send.", reply_markup=admin_kb())
                return
            if state == "premium_user":
                context.user_data["target_user_id"] = target.id
                context.user_data["state"] = "premium_duration"
                await update.effective_message.reply_text("Enter Premium duration, e.g. 1 second, 30 seconds, 5 minutes, 2 hours, 7 days, or 1 month.", reply_markup=admin_kb())
                return
            target_id = target.telegram_id
            if state == "disable_premium":
                if not target.is_premium:
                    clear_flow(context)
                    await update.effective_message.reply_text("This user does not have an active Premium subscription.", reply_markup=admin_kb())
                    return
                target.premium_until = None
                target.premium_activated_by = None
                # Commit the plan change before the expiry scanner reads it in its own app context.
                db.session.commit()
                # Preserve only bots that actually had owner-configured settings.
                disabled_bot_ids = apply_premium_expiry_resets(reason="disabled")
                configured_bot_ids = []
                for bot_id in disabled_bot_ids:
                    lifecycle = premium_lifecycle_for_bot(bot_id)
                    if lifecycle.get("configured_before_expiry") and lifecycle.get("backup"):
                        configured_bot_ids.append(bot_id)
                    lifecycle["notice_sent_to"] = [int(target.telegram_id)]
                    lifecycle["notice_completed"] = True
                    config = BotConfiguration.query.filter_by(bot_id=bot_id).first()
                    if config:
                        settings = dict(config.settings or {})
                        settings["_bw_lifecycle"] = lifecycle
                        config.settings = settings
                disabled_target_id = target.telegram_id
                disabled_target_name = target.first_name or "User"
                disabled_target_special_id = target.special_id
                disabled_target_username = target.username
                result = "Premium disabled successfully."
                if configured_bot_ids:
                    notice = (
                        "➖ PREMIUM DISABLED\n\n"
                        "Your Premium has been disabled. Your configured bot settings have been reset to Free defaults.\n\n"
                        "You can reconfigure your bots with Free settings, or purchase Premium again and use Return Data to restore each saved configuration.\n\n"
                        f"Name: {disabled_target_name}\n"
                        f"Username: @{disabled_target_username or 'Not set'}\n"
                        f"Special User ID: {disabled_target_special_id}\n"
                        f"Telegram ID: {disabled_target_id}\n"
                        "Plan: Free"
                    )
                else:
                    notice = "Your Premium has expired."
            elif state == "ban_user":
                context.user_data["target_user_id"] = target.id
                context.user_data["state"] = "ban_reason"
                await update.effective_message.reply_text("Enter the reason for banning this user.", reply_markup=admin_kb())
                return
            else:
                if not target.banned:
                    clear_flow(context)
                    await update.effective_message.reply_text("This user is not banned.", reply_markup=admin_kb())
                    return
                target.banned = False
                for bot in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                    if bot.was_active_before_ban:
                        bot.active = True
                    bot.was_active_before_ban = False
                result = "✅ User unbanned successfully."
                notice = "✅ Your BOT WORLD account has been unbanned.\n\nAll limitations on your account have been lifted."
            db.session.commit()
        clear_flow(context)
        if state == "disable_premium":
            countdowns = context.application.bot_data.setdefault("premium_countdowns", {})
            active_countdown = countdowns.pop(disabled_target_id, None)
            if active_countdown:
                task, countdown_chat_id, countdown_message_id = active_countdown
                task.cancel()
                try:
                    await context.bot.edit_message_text("Your Premium has been disabled.", chat_id=countdown_chat_id, message_id=countdown_message_id)
                except Exception:
                    log.exception("Could not update disabled Premium countdown")
        if state == "disable_premium":
            try:
                await context.bot.send_message(target_id, notice)
            except Exception:
                log.exception("Premium disabled but notification could not be delivered to user %s", target_id)
            await update.effective_message.reply_text("Premium disabled successfully.", reply_markup=admin_kb())
        else:
            await update.effective_message.reply_text(result, reply_markup=admin_kb())
            if notice:
                try:
                    await context.bot.send_message(target_id, notice)
                except Exception:
                    log.exception("Could not notify target user %s", target_id)
        return

    if state == "premium_duration":
        duration = parse_duration(text)
        if not duration:
            await update.effective_message.reply_text("Duration not recognized. Try 1 second, 30 seconds, 5 minutes, 2 hours, or 7 days.", reply_markup=admin_kb())
            return
        with flask_app.app_context():
            target = db.session.get(User, context.user_data.get("target_user_id"))
            if not target:
                clear_flow(context)
                await update.effective_message.reply_text("User not found.", reply_markup=admin_kb())
                return
            # Snapshot any expired Premium-created bots before renewing the owner.
            apply_premium_expiry_resets()
            expiry = utcnow() + duration
            target.premium_until = expiry
            target.premium_activated_by = int(OWNER_ID)
            activation_target_id = target.telegram_id
            activation_target_name = target.first_name or target.special_id
            activation_target_special_id = target.special_id
            activation_target_username = target.username
            db.session.commit()
        clear_flow(context)
        countdowns = context.application.bot_data.setdefault("premium_countdowns", {})
        previous = countdowns.pop(activation_target_id, None)
        if previous:
            previous[0].cancel()
            try:
                await context.bot.edit_message_text(
                    "♻️ This earlier Premium notice has been superseded by a new activation.",
                    chat_id=previous[1], message_id=previous[2])
            except Exception:
                log.exception("Could not close previous Premium countdown")
        activation_notice = (
            "💎 PREMIUM ACTIVATED SUCCESSFULLY\n\n"
            f"Hello {activation_target_name},\n\n"
            "Premium has been activated on your BOT WORLD account.\n\n"
            "👤 ACCOUNT DETAILS\n"
            f"Name: {activation_target_name}\n"
            f"Username: @{activation_target_username or 'Not set'}\n"
            f"Special User ID: {activation_target_special_id}\n"
            f"Telegram ID: {activation_target_id}\n\n"
            "💳 Plan: Premium\n"
            f"⏳ Duration: {text}\n"
            f"📅 Expiry: {context_duration(expiry)}\n"
            f"⌛ Time remaining: {remaining_label(expiry)}\n\n"
            "Thank you for using BOT WORLD."
        )
        try:
            sent = await context.bot.send_message(chat_id=activation_target_id, text=activation_notice)
        except Exception:
            log.exception("Premium activated but notification could not be delivered to user %s", activation_target_id)
        await update.effective_message.reply_text("Premium activated successfully.", reply_markup=admin_kb())
        return

    if state == "ban_reason":
        with flask_app.app_context():
            target = db.session.get(User, context.user_data.get("target_user_id"))
            if not target:
                clear_flow(context)
                await update.effective_message.reply_text("User not found.", reply_markup=admin_kb())
                return
            target.banned = True
            target.ban_reason = text
            created_bot_credentials = []
            for bot in CreatedBot.query.filter_by(owner_id=target.id, deleted=False).all():
                bot.was_active_before_ban, bot.active = bool(bot.active), False
                created_bot_credentials.append((bot.username, bot.encrypted_token))
            target_id = target.telegram_id
            db.session.commit()
        clear_flow(context)
        await update.effective_message.reply_text("✅ User banned successfully.", reply_markup=admin_kb())
        try:
            markup = appeal_markup()
            await context.bot.send_message(target_id, "🚫 Your BOT WORLD account is banned. The main menu and all BOT WORLD features are unavailable.", reply_markup=ReplyKeyboardRemove())
            await context.bot.send_message(target_id, banned_notice(text), reply_markup=markup)
        except Exception:
            log.warning("Central BOT WORLD ban notice could not be delivered to %s", target_id)
        created_bot_notice = (
            "🚫 YOUR BOT WORLD ACCOUNT HAS BEEN BANNED.\n\n"
            f"Reason: {text}\n\n"
            "This created bot has been disabled because its owner account is banned. "
            "To request an appeal, open BOT WORLD and use the Request an Appeal button in your ban notice."
        )
        for bot_username, encrypted_token in created_bot_credentials:
            try:
                with flask_app.app_context():
                    created_token = decrypt_token(encrypted_token)
                await asyncio.to_thread(
                    telegram_request, "sendMessage", created_token,
                    {"chat_id": target_id, "text": created_bot_notice}
                )
            except Exception as exc:
                log.warning("Created bot ban notice failed for @%s user=%s: %s",
                            bot_username or "unknown", target_id, str(exc)[:140])
        return

    if state == "message_user_content":
        target_id = context.user_data.get("message_user_target_id")
        target_name = context.user_data.get("message_user_target_name", "user")
        clear_flow(context)
        try:
            sent = await context.bot.send_message(
                chat_id=target_id,
                text=f"📩 NEW ADMIN MESSAGE\n\n{text}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Reply", callback_data=f"userreply:{uid}")]]))
            await update.effective_message.reply_text("✅ Message sent successfully.", reply_markup=admin_kb())
        except Exception as exc:
            await update.effective_message.reply_text(f"Message could not be delivered: {str(exc)[:160]}", reply_markup=admin_kb())
        return

    if state == "inbox_reply" and is_owner(uid):
        item_id = context.user_data.get("inbox_reply_id")
        try:
            with flask_app.app_context():
                item = db.session.get(InboxMessage, int(item_id)) if item_id else None
                if not item or item.status != "active":
                    raise RuntimeError("This inbox message is no longer the active queue item.")
                user = db.session.get(User, item.user_id)
                if not user:
                    raise RuntimeError("The message sender could not be found.")
                target_id = int(user.telegram_id)
                category = item.category
            reply_heading = "👑 BOT WORLD OWNER'S REPLY" if category == "support" else "💬 BOT WORLD ADMIN REPLY"
            await context.bot.send_message(
                chat_id=target_id,
                text=f"{reply_heading}\n\n{text}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Reply", callback_data=f"userreply:{uid}")]])
            )
            with flask_app.app_context():
                item = db.session.get(InboxMessage, int(item_id))
                if item and item.status == "active":
                    item.status = "replied"
                    item.handled_at = utcnow()
                    if item.category == "appeals":
                        appeal = Appeal.query.filter_by(user_id=item.user_id, message=item.message, status="open").first()
                        if appeal:
                            appeal.status = "reviewed"
                    elif item.category == "support":
                        support = SupportMessage.query.filter_by(user_id=item.user_id, message=item.message).order_by(SupportMessage.created_at.desc()).first()
                        if support:
                            support.reply = text
                            support.is_read = True
                    db.session.commit()
            clear_flow(context)
            await update.effective_message.reply_text("✅ Reply sent. Moving to the next queued message.", reply_markup=admin_kb())
            await dispatch_next_inbox_item(context)
        except Exception as exc:
            log.exception("Could not process queued inbox reply")
            await update.effective_message.reply_text(f"❌ Reply was not sent: {str(exc)[:180]}\nThe message remains in the queue.", reply_markup=admin_kb())
        return

    if state == "admin_reply" and is_owner(uid):
        target_id = context.user_data.get("support_target_id")
        try:
            if not target_id:
                raise RuntimeError("The reply recipient is missing. Tap the inline Reply button again.")
            sent = await context.bot.send_message(
                chat_id=int(target_id),
                text=f"💬 BOT WORLD ADMIN REPLY\n\n{text}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("↩️ Reply", callback_data=f"userreply:{uid}")
                ]]))
            clear_flow(context)
            log.info("Admin reply delivered: owner=%s target=%s message=%s", uid, target_id, sent.message_id)
            await update.effective_message.reply_text("✅ Reply sent successfully.", reply_markup=admin_kb())
        except Exception as exc:
            log.exception("Could not deliver admin reply to %s", target_id)
            await update.effective_message.reply_text(
                "❌ Reply could not be delivered. Check that the user has started BOT WORLD and has not blocked the bot.",
                reply_markup=admin_kb())
        return

    if state == "broadcast_message":
        audience = context.user_data.get("broadcast_audience", "all")
        clear_flow(context)
        with flask_app.app_context():
            query = User.query.filter_by(banned=False)
            if audience == "owners":
                query = query.join(CreatedBot, CreatedBot.owner_id == User.id).filter(CreatedBot.deleted.is_(False)).distinct()
            recipients = [u.telegram_id for u in query.all()]
        sent_count = failed = 0
        for recipient in recipients:
            try:
                await context.bot.send_message(recipient, text)
                sent_count += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.04)
        await update.effective_message.reply_text(f"📢 BROADCAST COMPLETE\n\nSent: {sent_count}\nFailed: {failed}", reply_markup=admin_kb())
        return




# --------------------------------------------------

# CREATED BOT USER EXPERIENCE (ADMIN PANEL EXCLUDED)

CHILD_MENU_ITEMS = {
    "account": ("👤 Account", "account"),
    "invite": ("👥 Invite", "invite"),
    "tasks": ("📋 Tasks", "tasks"),
    "bonus": ("🎁 Bonus", "bonus"),
    "gift": ("🎟 Gift Code", "gift"),
    "withdraw": ("💸 Withdraw", "withdraw"),
    "support": ("💬 Support", "support"),
    "statistics": ("📊 Statistics", "statistics"),
    "refresh": ("🔄 Refresh", "refresh"),
}


def child_menu_label(settings, key):
    defaults = CHILD_MENU_ITEMS[key][0]
    custom = dict(settings.get("menu_labels") or {})
    return str(custom.get(key, defaults))[:48]



def child_payment_watermark(settings):
    if settings.get("payment_watermark_removed"):
        return ""
    return str(settings.get("payment_watermark_username") or "@Bot_worldx_bot")


def child_config_item_label(settings, key, kind):
    field = "removed_menu_items" if kind == "keypad" else "removed_inline_menu_items"
    removed = key in set(settings.get(field) or [])
    return child_menu_label(settings, key) + (" ❌" if removed else "")


def child_config_items_keyboard(settings, kind, style=None):
    # The configuration picker is always inline; kind identifies the actual active user menu.
    keys = (["account", "invite", "tasks", "bonus", "gift", "withdraw", "support", "statistics"]
            if kind == "keypad" else ["invite", "tasks", "bonus", "gift", "withdraw", "support", "statistics", "refresh"])
    rows = [[InlineKeyboardButton(
        child_config_item_label(settings, key, kind),
        callback_data=f"user:config:item:{kind}:{key}"
    )] for key in keys]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="user:admin_config")])
    return InlineKeyboardMarkup(rows)


def child_config_item_action_keyboard(settings, kind, key, style=None):
    field = "removed_menu_items" if kind == "keypad" else "removed_inline_menu_items"
    removed = key in set(settings.get(field) or [])
    toggle_label = "➕ Add" if removed else "🗑 Remove"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Rename", callback_data=f"user:config:rename:{kind}:{key}"),
         InlineKeyboardButton(toggle_label, callback_data=f"user:config:toggle:{kind}:{key}")],
        [InlineKeyboardButton("⬅️ Back", callback_data=f"user:config:menu:{kind}")]
    ])


def child_config_root_keyboard(style=None):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏠 Main Menu", callback_data="user:config:menu:root")],
        [InlineKeyboardButton("💳 Created By Username", callback_data="user:config:watermark")],
        [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
    ])


def child_config_watermark_keyboard(style=None):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Set Created By Username", callback_data="user:config:watermark:set")],
        [InlineKeyboardButton("🗑 Remove Created By Username", callback_data="user:config:watermark:remove")],
        [InlineKeyboardButton("⬅️ Configuration", callback_data="user:admin_config")]
    ])


def child_user_keyboard(settings=None):
    settings = settings or {}
    keys = ["account", "invite", "tasks", "bonus", "gift", "withdraw", "support", "statistics"]
    removed = set(settings.get("removed_menu_items") or [])
    keys = [key for key in keys if key not in removed]
    labels = [child_menu_label(settings, key) for key in keys]
    rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
    return ReplyKeyboardMarkup(rows or [["Menu"]], resize_keyboard=True, is_persistent=True)


def child_inline_menu_keyboard(settings=None):
    settings = settings or {}
    keys = ["invite", "tasks", "bonus", "gift", "withdraw", "support", "statistics", "refresh"]
    removed = set(settings.get("removed_inline_menu_items") or [])
    keys = [key for key in keys if key not in removed]
    rows = []
    for i in range(0, len(keys), 2):
        rows.append([
            InlineKeyboardButton(child_menu_label(settings, key), callback_data=f"user:menu:{key}")
            for key in keys[i:i + 2]
        ])
    return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("🔄 Refresh", callback_data="user:menu:refresh")]])


def child_account_summary(record_id, uid, telegram_user):
    with flask_app.app_context():
        user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
        settings = child_settings(record_id)
        identity_status = ("Verified" if user and user.identity_verified else "Unverified") if settings.get("verification_enabled", False) else "Not required"
        balance = child_money(user.balance if user else 0)
        invite_count = BotUser.query.filter_by(bot_id=record_id, referred_by=user.id).count() if user else 0
        withdrawn_total = db.session.query(
            db.func.coalesce(db.func.sum(BotWithdrawal.amount), 0)
        ).filter_by(bot_id=record_id, bot_user_id=user.id).scalar() if user else 0
    return (
        f"👤 MY ACCOUNT\n\n"
        f"Name: {telegram_user.full_name}\n"
        f"Username: @{telegram_user.username or 'Not set'}\n"
        f"Telegram ID: {uid}\n\n"
        f"💰 Balance: {balance}\n"
        f"🛡️ Verification: {identity_status}\n"
        f"👥 Total Invites: {invite_count}\n"
        f"💸 Total Withdrawn: {child_money(withdrawn_total)}"
    )


CHILD_CURRENCY_SYMBOL = ContextVar("child_currency_symbol", default="₦")
CHILD_CURRENCIES = {
    "NGN": ("Nigerian Naira", "₦"), "USD": ("US Dollar", "$"), "EUR": ("Euro", "€"),
    "GBP": ("British Pound", "£"), "GHS": ("Ghanaian Cedi", "₵"), "KES": ("Kenyan Shilling", "KSh"),
    "ZAR": ("South African Rand", "R"), "UGX": ("Ugandan Shilling", "USh"), "TZS": ("Tanzanian Shilling", "TSh"),
    "XOF": ("West African CFA Franc", "CFA"), "XAF": ("Central African CFA Franc", "FCFA"),
    "CAD": ("Canadian Dollar", "C$"), "AUD": ("Australian Dollar", "A$"), "NZD": ("New Zealand Dollar", "NZ$"),
    "INR": ("Indian Rupee", "₹"), "PKR": ("Pakistani Rupee", "₨"), "BDT": ("Bangladeshi Taka", "৳"),
    "CNY": ("Chinese Yuan", "¥"), "JPY": ("Japanese Yen", "¥"), "KRW": ("South Korean Won", "₩"),
    "AED": ("UAE Dirham", "د.إ"), "SAR": ("Saudi Riyal", "﷼"), "QAR": ("Qatari Riyal", "ر.ق"),
    "TRY": ("Turkish Lira", "₺"), "CHF": ("Swiss Franc", "CHF"), "SEK": ("Swedish Krona", "kr"),
    "NOK": ("Norwegian Krone", "kr"), "DKK": ("Danish Krone", "kr"), "BRL": ("Brazilian Real", "R$"),
    "MXN": ("Mexican Peso", "Mex$"), "EGP": ("Egyptian Pound", "E£"), "MAD": ("Moroccan Dirham", "د.م."),
    "IDR": ("Indonesian Rupiah", "Rp"), "MYR": ("Malaysian Ringgit", "RM"), "SGD": ("Singapore Dollar", "S$"),
    "THB": ("Thai Baht", "฿"), "PHP": ("Philippine Peso", "₱"), "VND": ("Vietnamese Dong", "₫"),
    "RUB": ("Russian Ruble", "₽"), "PLN": ("Polish Złoty", "zł"), "UAH": ("Ukrainian Hryvnia", "₴"),
}
CHILD_CURRENCY_CODES = tuple(CHILD_CURRENCIES)

def child_money(value):
    try:
        amount = f"{float(value or 0):,.2f}"
    except (TypeError, ValueError):
        amount = "0.00"
    symbol = CHILD_CURRENCY_SYMBOL.get()
    if symbol.isalnum() or len(symbol) > 2:
        return f"{symbol} {amount}"
    return f"{symbol}{amount}"


CHILD_CURRENCY_NAME = ContextVar("child_currency_name", default="Nigerian Naira")
CHILD_CURRENCY_CODE = ContextVar("child_currency_code", default="NGN")

def resolve_child_currency_name(currency_name):
    cleaned = " ".join(str(currency_name or "").strip().lower().replace("_", " ").replace("-", " ").split())
    aliases = {
        "naira": "NGN", "nigerian naira": "NGN", "ngn": "NGN",
        "dollar": "USD", "dollars": "USD", "us dollar": "USD", "usd": "USD", "united states dollar": "USD",
        "usdt": "USDT", "tether": "USDT", "tether usd": "USDT", "tether us dollar": "USDT",
        "pound": "GBP", "british pound": "GBP", "gbp": "GBP",
        "euro": "EUR", "euros": "EUR", "eur": "EUR",
        "cedi": "GHS", "ghanaian cedi": "GHS", "ghs": "GHS",
        "kenyan shilling": "KES", "kes": "KES",
        "rand": "ZAR", "south african rand": "ZAR", "zar": "ZAR",
        "bitcoin": "BTC", "btc": "BTC",
    }
    code = aliases.get(cleaned)
    if not code:
        for known_code, (known_name, _) in CHILD_CURRENCIES.items():
            if cleaned in {known_code.lower(), known_name.lower()}:
                code = known_code
                break
    if code == "USDT":
        return "Tether (USDT)", "USDT", "USDT"
    if code == "BTC":
        return "Bitcoin", "BTC", "₿"
    if code in CHILD_CURRENCIES:
        known_name, known_symbol = CHILD_CURRENCIES[code]
        return known_name, code, known_symbol
    display_name = " ".join(str(currency_name).strip().split())
    return display_name, "CUSTOM", display_name

def child_set_currency_context(record_id):
    with flask_app.app_context():
        settings = child_settings(record_id)
    saved_name = settings.get("currency_name")
    if not saved_name:
        legacy_code = str(settings.get("currency_code", "NGN")).upper()
        saved_name = CHILD_CURRENCIES.get(legacy_code, ("Nigerian Naira", "₦"))[0]
    resolved_name, resolved_code, resolved_symbol = resolve_child_currency_name(saved_name)
    CHILD_CURRENCY_SYMBOL.set(resolved_symbol)
    CHILD_CURRENCY_NAME.set(resolved_name)
    CHILD_CURRENCY_CODE.set(resolved_code)


EARNING_SETTING_KEYS = ("referral_reward", "minimum_withdrawal", "maximum_withdrawal", "bonus_amount", "welcome_bonus", "withdrawal_fee", "withdrawal_percentage")


def earning_settings_text(values):
    fixed, percent, daily = values.get("withdrawal_fee"), values.get("withdrawal_percentage"), values.get("bonus_amount")
    welcome = values.get("welcome_bonus")
    currency_symbol = CHILD_CURRENCY_SYMBOL.get()
    return ("💰 EARNING SETTINGS\n\n"
        f"Currency: {CHILD_CURRENCY_NAME.get()}\n"
        f"Referral Reward: {child_money(values.get('referral_reward', 0))}\n"
        f"Minimum Withdrawal: {child_money(values.get('minimum_withdrawal', 0))}\n"
        f"Maximum Withdrawal: {child_money(values.get('maximum_withdrawal', 0))}\n"
        f"Daily Bonus: {child_money(daily) if daily not in (None, '', 0, '0') else 'OFF'}\n"
        f"Welcome Bonus: {child_money(welcome) if welcome not in (None, '', 0, '0') else 'OFF'}\n"
        f"Withdrawal Fee: {child_money(fixed) if fixed not in (None, '', 0, '0') else 'OFF'}\n"
        f"Withdrawal Percentage: {str(percent) + '%' if percent not in (None, '', 0, '0') else 'OFF'}\n\n"
        "These settings apply only to this created bot.")


def earning_settings_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💱 Set Currency", callback_data="user:earning:currency:set")],
        [InlineKeyboardButton("Set Referral Reward", callback_data="user:earning:set:referral_reward")],
        [InlineKeyboardButton("Set Minimum Withdrawal", callback_data="user:earning:set:minimum_withdrawal"), InlineKeyboardButton("Set Maximum Withdrawal", callback_data="user:earning:set:maximum_withdrawal")],
        [InlineKeyboardButton("Create Gift Code", callback_data="user:earning:gift:create"), InlineKeyboardButton("Gift Codes", callback_data="user:earning:gift:list:0")],
        [InlineKeyboardButton("Set Daily Bonus", callback_data="user:earning:set:bonus_amount"), InlineKeyboardButton("Delete Daily Bonus", callback_data="user:earning:remove:bonus_amount")],
        [InlineKeyboardButton("Set Welcome Bonus", callback_data="user:earning:set:welcome_bonus"), InlineKeyboardButton("Remove Welcome Bonus", callback_data="user:earning:remove:welcome_bonus")],
        [InlineKeyboardButton("Set Withdrawal Fee", callback_data="user:earning:set:withdrawal_fee"), InlineKeyboardButton("Remove Withdrawal Fee", callback_data="user:earning:remove:withdrawal_fee")],
        [InlineKeyboardButton("Set Withdrawal Percentage", callback_data="user:earning:set:withdrawal_percentage"), InlineKeyboardButton("Remove Withdrawal Percentage", callback_data="user:earning:remove:withdrawal_percentage")],
        [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
    ])


async def show_child_earning_settings(message, record_id):
    with flask_app.app_context():
        values = child_settings(record_id)
    await message.reply_text(earning_settings_text(values), reply_markup=earning_settings_keyboard())


WITHDRAWAL_FORMATS = {
"pending": [
"⏳ WITHDRAWAL PENDING\nUser ID: {user_id}\nAmount: {amount}\nFee: {fee}\nNet Payout: {net_amount}\nWallet: {wallet}\nDate: {date}\nCreated By: {created_by}\nSTATUS: PENDING",
"⏳ PENDING | ID: {user_id}\nAmount: {amount} | Fee: {fee}\nNet: {net_amount}\nWallet: {wallet}\nDate: {date}\nBy: {created_by}\nSTATUS: PENDING",
"WITHDRAWAL\n⏳ PENDING\n{user_id}\n{amount} Amount\n{fee} Fee\n{net_amount} Net Payout\n{wallet} Wallet\n{date}\nCreated By: {created_by}\nSTATUS: PENDING"
],
"paid": [
"✅ WITHDRAWAL PAID\nUser ID: {user_id}\nAmount: {amount}\nFee: {fee}\nNet Payout: {net_amount}\nWallet: {wallet}\nDate: {date}\nCreated By: {created_by}\nSTATUS: PAID",
"✅ PAID | ID: {user_id}\nAmount: {amount} | Fee: {fee}\nNet: {net_amount}\nWallet: {wallet}\nDate: {date}\nBy: {created_by}\nSTATUS: PAID",
"WITHDRAWAL\n✅ PAID\n{user_id}\n{amount} Amount\n{fee} Fee\n{net_amount} Net Payout\n{wallet} Wallet\n{date}\nCreated By: {created_by}\nSTATUS: PAID"
],
"rejected": [
"❌ WITHDRAWAL REJECTED\nUser ID: {user_id}\nAmount: {amount}\nFee: {fee}\nNet Payout: {net_amount}\nWallet: {wallet}\nDate: {date}\nCreated By: {created_by}\nSTATUS: REJECTED",
"❌ REJECTED | ID: {user_id}\nAmount: {amount} | Fee: {fee}\nNet: {net_amount}\nWallet: {wallet}\nDate: {date}\nBy: {created_by}\nSTATUS: REJECTED",
"WITHDRAWAL\n❌ REJECTED\n{user_id}\n{amount} Amount\n{fee} Fee\n{net_amount} Net Payout\n{wallet} Wallet\n{date}\nCreated By: {created_by}\nSTATUS: REJECTED"
]
}

def withdrawal_settings_keyboard(settings, premium):
    auto_approve = bool(settings.get("auto_approve_withdrawals"))
    payment_channel = settings.get("payment_channel")
    has_payment_channel = isinstance(payment_channel, dict) and bool(payment_channel.get("chat_id"))
    rows = [
        [InlineKeyboardButton("🟢 Turn On Withdrawal", callback_data="user:wd:enable:on"),
         InlineKeyboardButton("🔴 Turn Off Withdrawal", callback_data="user:wd:enable:off")],
        [InlineKeyboardButton("📅 Set Withdrawal Limit", callback_data="user:wd:limits"),
         InlineKeyboardButton("🗑 Remove Withdrawal Limit", callback_data="user:wd:limitremove")],
        [InlineKeyboardButton("🖼 Set Withdrawal Photo", callback_data="user:wd:photo:set"),
         InlineKeyboardButton("🗑 Remove Withdrawal Photo", callback_data="user:wd:photo:remove")],
        [InlineKeyboardButton("📝 Set Withdrawal Format", callback_data="user:wd:format")],
    ]
    if premium and has_payment_channel:
        rows.append([InlineKeyboardButton(
            "🔴 Turn Off Auto Approval" if auto_approve else "🟢 Turn On Auto Approval",
            callback_data="user:wd:approval:" + ("off" if auto_approve else "on")
        )])
    rows.append([InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")])
    return InlineKeyboardMarkup(rows)


async def show_withdrawal_settings(message, context):
    rid = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        settings = child_settings(rid)
        owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
        premium = bool(owner and owner.is_premium)
        payment_channel = settings.get("payment_channel")
        has_payment_channel = isinstance(payment_channel, dict) and bool(payment_channel.get("chat_id"))
        if premium and not has_payment_channel and not settings.get("auto_approve_withdrawals"):
            config = BotConfiguration.query.filter_by(bot_id=rid).first()
            if not config:
                config = BotConfiguration(bot_id=rid, settings={})
                db.session.add(config)
            values = dict(config.settings or {})
            values["auto_approve_withdrawals"] = True
            values.pop("approve_withdrawals", None)
            config.settings = values
            db.session.commit()
            settings["auto_approve_withdrawals"] = True
        withdrawal_state = "ON" if settings.get("withdrawal_enabled", True) is not False else "OFF"
    auto_state = "ON" if settings.get("auto_approve_withdrawals") else "OFF"
    payment_state = "Added" if has_payment_channel else "Not added"
    await message.reply_text(
        "💳 WITHDRAWAL SETTINGS\n\n"
        f"Withdrawal: {withdrawal_state}\n"
        f"Payment Channel: {payment_state}\n"
        f"Auto Approval: {auto_state}\n"
        f"Daily Amount Limit: {child_money(settings.get('daily_withdrawal_amount_limit')) if settings.get('daily_withdrawal_amount_limit') is not None else 'Not set'}\n"
        f"Daily Withdrawal Count: {settings.get('daily_withdrawal_count_limit') if settings.get('daily_withdrawal_count_limit') is not None else 'Not set'}",
        reply_markup=withdrawal_settings_keyboard(settings, premium))

def withdrawal_format_text(status, page, context):
    sample = {"user_id":"123456789","amount":child_money(5000),"fee":child_money(100),
      "net_amount":child_money(4900),"wallet":"Bank Name, Account Number","date":"01 January 2027",
      "created_by":"@YourCreatedBot"}
    return WITHDRAWAL_FORMATS[status][page].format(**sample)

def withdrawal_status_text(status, withdrawal, user, context, reason="Not provided"):
    created = withdrawal.created_at
    if created and created.tzinfo:
        created = created.astimezone(timezone(timedelta(hours=1)))
    settings = child_settings(withdrawal.bot_id)
    page = max(0,min(2,int(settings.get("withdrawal_format_"+status,0) or 0)))
    watermark = "" if settings.get("payment_watermark_removed") else str(
        settings.get("payment_watermark_username") or "@Bot_worldx_bot"
    )
    created_by = watermark
    rendered = WITHDRAWAL_FORMATS[status][page].format(
        user_id=user.telegram_id,
        amount=child_money(withdrawal.amount), fee=child_money(withdrawal.fee),
        net_amount=child_money(withdrawal.net_amount), wallet=withdrawal.account,
        date=created.strftime("%d %B %Y, %I:%M %p") if created else "Not available",
        created_by=created_by)
    if not created_by:
        rendered = re.sub(r"(?im)^.*created by:\s*.*(?:\n|$)", "", rendered)
    return rendered

async def send_withdrawal_status(bot, chat_id, status, withdrawal, user, context, reason="Not provided", suffix=""):
    # ORM instances may have been detached after the withdrawal transaction committed.
    # Capture primary keys, then reload both records in the active app/database session.
    # Read ORM identity metadata without touching expired attributes on detached instances.
    withdrawal_identity = sa_inspect(withdrawal).identity
    user_identity = sa_inspect(user).identity
    if not withdrawal_identity or not user_identity:
        raise LookupError("Withdrawal receipt records have no database identity.")
    withdrawal_id = int(withdrawal_identity[0])
    user_id = int(user_identity[0])
    rid = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        fresh_withdrawal = db.session.get(BotWithdrawal, withdrawal_id)
        fresh_user = db.session.get(BotUser, user_id)
        if not fresh_withdrawal or not fresh_user:
            raise LookupError(
                f"Withdrawal receipt records not found: withdrawal={withdrawal_id}, user={user_id}"
            )
        photo = child_settings(rid).get("withdrawal_photo_" + status)
        caption = withdrawal_status_text(status, fresh_withdrawal, fresh_user, context, reason)
        if suffix:
            caption += "\n\n" + suffix.strip()
    if photo:
        await bot.send_photo(chat_id=chat_id, photo=photo, caption=caption)
    else:
        await bot.send_message(chat_id=chat_id, text=caption)


def child_all_tasks(settings):
    return list(settings.get("tasks", []) or []) + list(settings.get("auto_approve_tasks", []) or [])


def child_task_settings_keyboard(premium):
    rows = [
        [InlineKeyboardButton("➕ Add Task", callback_data="user:taskadmin:add:normal"),
         InlineKeyboardButton("➖ Remove Task", callback_data="user:taskadmin:remove:normal")],
        [InlineKeyboardButton("📊 View Task Statistics", callback_data="user:taskadmin:stats")],
        [InlineKeyboardButton("🧾 Set Task Before Withdrawal", callback_data="user:taskadmin:withdraw")],
    ]
    if premium:
        rows.extend([
            [InlineKeyboardButton("➕ Set Auto Approve Telegram Tasks", callback_data="user:taskadmin:add:auto")],
            [InlineKeyboardButton("➖ Remove Auto Approve Telegram Tasks", callback_data="user:taskadmin:remove:auto")],
        ])
    rows.append([InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")])
    return InlineKeyboardMarkup(rows)


async def show_child_balance_settings(target):
    await target.reply_text(
        "💰 BALANCE SETTINGS\n\nChoose an action:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add User Balance", callback_data="user:balance:add")],
            [InlineKeyboardButton("➖ Deduct User Balance", callback_data="user:balance:deduct")],
            [InlineKeyboardButton("🌐 Check Bot's Total Balance", callback_data="user:balance:total")],
            [InlineKeyboardButton("🔎 Check User Balance", callback_data="user:balance:check")],
            [InlineKeyboardButton("🧹 Clear Balance History", callback_data="user:balance:clear")],
            [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
        ])
    )


async def show_child_task_settings(message, context):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    owner_id = child_admin_id(context)
    with flask_app.app_context():
        settings = child_settings(record_id)
        owner = User.query.filter_by(telegram_id=owner_id).first()
        premium = bool(owner and owner.is_premium)
        tasks = list(settings.get("tasks", []) or [])
        automatic = list(settings.get("auto_approve_tasks", []) or [])
        enabled = bool(settings.get("task_before_withdrawal_enabled"))
        required = int(settings.get("task_before_withdrawal_count", 0) or 0)
    await message.reply_text(
        "📋 TASK SETTINGS\n\n"
        f"Normal Tasks: {len(tasks)}\nAuto Approve Telegram Tasks: {len(automatic)}\n"
        f"Task Before Withdrawal: {'ON' if enabled else 'OFF'}"
        + (f" ({required} approved tasks required)" if enabled else ""),
        reply_markup=child_task_settings_keyboard(premium)
    )


async def show_child_gift_codes(message, record_id, page=0):
    size = 10
    with flask_app.app_context():
        query = GiftCode.query.filter_by(bot_id=record_id)
        total = query.count()
        last = max(0, (total - 1) // size)
        page = max(0, min(int(page or 0), last))
        codes = query.order_by(GiftCode.created_at.desc()).offset(page * size).limit(size).all()
        rows, sections = [], []
        for gift in codes:
            used = GiftCodeRedemption.query.filter_by(gift_code_id=gift.id, bot_id=record_id).count()
            sections.append(f"🎟 {gift.code}\nAmount: {child_money(gift.amount)}\nUsed: {used}/{gift.max_uses}")
            rows.append([InlineKeyboardButton("🗑 Delete " + gift.code, callback_data=f"user:earning:gift:delete:{gift.id}")])
    if not codes:
        await message.reply_text("🎟 GIFT CODES\n\nNo gift codes have been created for this bot.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Earning Settings", callback_data="user:earning:open")]]))
        return
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"user:earning:gift:list:{page-1}"))
    if page < last:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"user:earning:gift:list:{page+1}"))
    if nav: rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ Earning Settings", callback_data="user:earning:open")])
    await message.reply_text(f"🎟 GIFT CODES (Page {page+1}/{last+1})\n\n" + "\n\n────────────\n\n".join(sections), reply_markup=InlineKeyboardMarkup(rows))


def child_settings(record_id):
    config = BotConfiguration.query.filter_by(bot_id=record_id).first()
    values = dict(config.settings or {}) if config and isinstance(config.settings, dict) else {}
    # Preserve the previous manual-review choice when migrating the legacy setting.
    if "auto_approve_withdrawals" not in values and "approve_withdrawals" in values:
        values["auto_approve_withdrawals"] = bool(values.get("approve_withdrawals"))
    for key in EARNING_SETTING_KEYS:
        values.setdefault(key, 0)
    return values


def child_user(record_id, tg_user, referrer_id=None):
    user = BotUser.query.filter_by(bot_id=record_id, telegram_id=tg_user.id).first()
    created = user is None
    if created:
        user = BotUser(bot_id=record_id, telegram_id=tg_user.id,
                       username=tg_user.username, first_name=tg_user.first_name or "User",
                       balance=0)
        if referrer_id and int(referrer_id) != int(tg_user.id):
            referrer = BotUser.query.filter_by(bot_id=record_id, telegram_id=int(referrer_id)).first()
            if referrer:
                user.referred_by = referrer.id
        db.session.add(user)
    else:
        user.username = tg_user.username
        user.first_name = tg_user.first_name or user.first_name
    # This function is called only after BOT WORLD confirms channel membership.
    user.channel_verified = True
    db.session.commit()
    return user, created


def child_admin_id(context):
    return int(context.application.bot_data.get("botworld_owner_id", 0) or 0)


ADMIN_PERMISSION_LABELS = [
    ("broadcast", "📢 Broadcast"),
    ("earning_settings", "💰 Earning Settings"),
    ("font_settings", "🔤 Font / Menu Style"),
    ("task_settings", "📋 Task Settings"),
    ("balance_settings", "💰 Balance Settings"),
    ("withdrawal_settings", "💳 Withdrawal Settings"),
    ("channel_force", "➕ Add / Remove Force Join Channels"),
    ("channel_normal", "➕ Add / Remove Normal Channels"),
    ("channel_payment", "➕ Add / Remove Payment Channel"),
    ("channel_whatsapp", "➕ Add / Remove WhatsApp Channels"),
    ("channel_security", "🔐 Channel Security"),
]
CHANNEL_PERMISSION_KEYS = {"channel_force","channel_normal","channel_payment","channel_whatsapp","channel_security"}

def child_admin_permission_for_callback(data):
    if data == "user:admin_home":
        return "__any__"
    if data.startswith(("user:admin_config", "user:config:")):
        return "configuration"
    if data.startswith("user:admin_broadcast"):
        return "broadcast"
    if data.startswith(("user:admin_earnings", "user:earning:")):
        return "earning_settings"
    if data.startswith("user:admin_font"):
        return "font_settings"
    if data.startswith("user:admin_config") or data.startswith("user:config:"):
        return "configuration"
    if data.startswith(("user:admin_tasks", "user:taskadmin:", "user:taskstatus", "user:taskreview:")):
        return "task_settings"
    if data.startswith(("user:admin_balance", "user:balance:")):
        return "balance_settings"
    if data.startswith(("user:admin_withdrawal", "user:wd:")):
        return "withdrawal_settings"
    if data.startswith("user:admin_channels"):
        return "channel_settings"
    if data.startswith("user:channel_add:force") or data.startswith("user:channel_list:force") or data.startswith("user:channel_remove:force"):
        return "channel_force"
    if data.startswith("user:channel_add:normal") or data.startswith("user:channel_list:normal") or data.startswith("user:channel_remove:normal"):
        return "channel_normal"
    if data.startswith("user:channel_add:payment") or data.startswith("user:channel_remove:payment"):
        return "channel_payment"
    if data.startswith("user:channel_add:whatsapp") or data.startswith("user:channel_list:whatsapp") or data.startswith("user:channel_remove:whatsapp"):
        return "channel_whatsapp"
    if data.startswith("user:channel_security"):
        return "channel_security"
    return None

def child_admin_permission_for_state(state):
    if not state:
        return None
    if state == "admin_broadcast_message": return "broadcast"
    if state.startswith(("earning_set:", "earning_gift_", "channel_add_", "channel_remove_")): 
        if state.startswith("earning_"): return "earning_settings"
        if "force" in state: return "channel_force"
        if "normal" in state: return "channel_normal"
        if "payment" in state: return "channel_payment"
        if "whatsapp" in state: return "channel_whatsapp"
    if state.startswith(("withdrawal_",)): return "withdrawal_settings"
    if state.startswith(("config_",)): return "configuration"
    if state.startswith(("balance_",)): return "balance_settings"
    if state.startswith(("task_",)): return "task_settings"
    return None

def child_admin_allowed(context, telegram_id, permission):
    owner_id = child_admin_id(context)
    if int(telegram_id) == owner_id:
        return True
    if not permission:
        return False
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        admin = BotAdmin.query.filter_by(bot_id=record_id, telegram_id=int(telegram_id)).first()
        permissions = dict(admin.permissions or {}) if admin else {}
        if not admin:
            return False
        if permission == "__any__":
            return any(bool(v) for v in permissions.values())
        if permission == "channel_settings":
            return any(bool(permissions.get(k)) for k in CHANNEL_PERMISSION_KEYS)
        return bool(permissions.get(permission, False))

def child_admin_panel_keyboard(context, telegram_id):
    owner = int(telegram_id) == child_admin_id(context)
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        admin = None if owner else BotAdmin.query.filter_by(bot_id=record_id, telegram_id=int(telegram_id)).first()
        permissions = dict(admin.permissions or {}) if admin else {}
        owner_user = User.query.filter_by(telegram_id=child_admin_id(context)).first()
        owner_is_premium = bool(owner_user and owner_user.is_premium)
        can_restore = bool(owner and owner_is_premium and
                           (lambda x: x.get("expired") and x.get("created_with_premium")
                            and x.get("configured_before_expiry") and isinstance(x.get("backup"), dict))(premium_lifecycle_for_bot(record_id)))
    controls = []
    if owner or permissions.get("broadcast"): controls.append(InlineKeyboardButton("📢 Broadcast", callback_data="user:admin_broadcast"))
    channel_access = owner or any(permissions.get(k) for k in CHANNEL_PERMISSION_KEYS)
    if channel_access: controls.append(InlineKeyboardButton("⚙️ Channel Settings", callback_data="user:admin_channels"))
    if owner or permissions.get("earning_settings"): controls.append(InlineKeyboardButton("💰 Earning Settings", callback_data="user:admin_earnings"))
    if owner or permissions.get("font_settings"): controls.append(InlineKeyboardButton("🔤 Font", callback_data="user:admin_font"))
    if owner or permissions.get("task_settings"): controls.append(InlineKeyboardButton("📋 Task Settings", callback_data="user:admin_tasks"))
    if owner or permissions.get("balance_settings"): controls.append(InlineKeyboardButton("💰 Balance Settings", callback_data="user:admin_balance"))
    if owner or permissions.get("withdrawal_settings"): controls.append(InlineKeyboardButton("💳 Withdrawal Settings", callback_data="user:admin_withdrawal"))
    if owner and owner_is_premium: controls.append(InlineKeyboardButton("⚙️ Configuration", callback_data="user:admin_config"))
    if owner: controls.append(InlineKeyboardButton("🛡️ Status Settings", callback_data="user:admin_status"))
    rows = [controls[i:i + 2] for i in range(0, len(controls), 2)]
    if owner:
        rows.append([InlineKeyboardButton("👥 Admin Management", callback_data="user:admin_manage:open")])
    if can_restore:
        rows.append([InlineKeyboardButton("♻️ Return Data", callback_data="user:premium_return:ask")])
    return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("⬅️ User Menu", callback_data="user:menu:home")]])

def child_admin_management_keyboard(premium):
    rows = [
        [InlineKeyboardButton("➕ Add Admin", callback_data="user:admin_manage:add"),
         InlineKeyboardButton("➖ Remove Admin", callback_data="user:admin_manage:remove")],
        [InlineKeyboardButton("👥 View Current Admins", callback_data="user:admin_manage:current"),
         InlineKeyboardButton("📜 View Admin History", callback_data="user:admin_manage:history")],
    ]
    if premium:
        rows.append([InlineKeyboardButton("🔐 Set Admin Permission", callback_data="user:admin_manage:permissions")])
    rows.append([InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")])
    return InlineKeyboardMarkup(rows)

def child_admin_permission_keyboard(context, page):
    selected = list(context.user_data.get("admin_permission_targets", []))
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    keys = CHANNEL_PERMISSION_KEYS if page == "channels" else {k for k, _ in ADMIN_PERMISSION_LABELS if k not in CHANNEL_PERMISSION_KEYS}
    with flask_app.app_context():
        admins = BotAdmin.query.filter(BotAdmin.bot_id == record_id, BotAdmin.telegram_id.in_(selected)).all() if selected else []
        perms = {int(a.telegram_id): dict(a.permissions or {}) for a in admins}
    rows = []
    for key, label in ADMIN_PERMISSION_LABELS:
        if key not in keys: continue
        allowed = bool(selected) and all(perms.get(uid, {}).get(key, False) for uid in selected)
        rows.append([InlineKeyboardButton(("✅ ALLOW " if allowed else "🚫 DENY ") + label,
                                          callback_data=f"user:admin_manage:perm_toggle:{page}:{key}")])
    rows.append([InlineKeyboardButton("➡️ Next: Channel Settings" if page == "panel" else "💾 Save Permissions",
                                      callback_data="user:admin_manage:perm_next" if page == "panel" else "user:admin_manage:perm_save")])
    if page == "channels":
        rows.append([InlineKeyboardButton("⬅️ Previous: Admin Panel", callback_data="user:admin_manage:perm_back")])
    rows.append([InlineKeyboardButton("⬅️ Admin Management", callback_data="user:admin_manage:open")])
    return InlineKeyboardMarkup(rows)

async def child_admin_log(context, telegram_id, action):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    try:
        with flask_app.app_context():
            db.session.add(AdminActionLog(bot_id=record_id, admin_telegram_id=int(telegram_id), action=str(action)[:300]))
            db.session.commit()
    except Exception:
        db.session.rollback()
        log.exception("Could not record created-bot admin action")

async def child_menu(message, name, first_visit=False, welcome_bonus_notice="", record_id=None, telegram_user=None, context=None):
    suffix = "Your account is ready. Choose an option below." if first_visit else "Select an option below."
    with flask_app.app_context():
        settings = child_settings(record_id) if record_id is not None else {}
        previous = (BotUser.query.filter_by(bot_id=record_id, telegram_id=telegram_user.id).first()
                    if record_id is not None and telegram_user is not None else None)
        old_menu_id = (previous.menu_message_id if previous and previous.menu_message_id
                       else context.user_data.get("child_main_menu_message_id") if context is not None else None)
        old_menu_chat_id = (previous.menu_chat_id if previous and previous.menu_chat_id
                            else context.user_data.get("child_main_menu_chat_id") if context is not None else None)
    style = settings.get("menu_style", "keypad")
    removal_notice = None
    if style == "inline":
        removal_notice = await context.bot.send_message(
            chat_id=message.chat_id, text="Updating menu…", reply_markup=ReplyKeyboardRemove()
        )
    if old_menu_id and old_menu_chat_id:
        try:
            await context.bot.delete_message(chat_id=int(old_menu_chat_id), message_id=int(old_menu_id))
        except Exception as exc:
            log.info("Previous user menu could not be deleted: %s", str(exc)[:160])
    if style == "inline" and context is not None and telegram_user is not None and record_id is not None:
        account = child_account_summary(record_id, telegram_user.id, telegram_user)
        sent_menu = await message.reply_text(
            f"👋 Welcome to {name}!\n\n{suffix}{welcome_bonus_notice}\n\n{account}",
            reply_markup=child_inline_menu_keyboard(settings)
        )
    else:
        sent_menu = await message.reply_text(
            f"👋 Welcome to {name}!\n\n{suffix}{welcome_bonus_notice}",
            reply_markup=child_user_keyboard(settings)
        )
        style = "keypad"
    if context is not None:
        context.user_data["child_main_menu_message_id"] = sent_menu.message_id
        context.user_data["child_main_menu_chat_id"] = sent_menu.chat_id
        context.user_data["child_main_menu_style"] = style
    if record_id is not None and telegram_user is not None:
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=telegram_user.id).first()
            if user:
                user.menu_message_id = sent_menu.message_id
                user.menu_chat_id = sent_menu.chat_id
                db.session.commit()
    if removal_notice:
        try:
            await context.bot.delete_message(chat_id=removal_notice.chat_id, message_id=removal_notice.message_id)
        except Exception:
            pass


async def verify_created_bot_member(user_details):
    """
    Central membership relay: created bots submit the user's Telegram details
    here; BOT WORLD's own token performs the membership check because BOT WORLD
    is the administrator of @Elior_updates. Child-bot tokens are never used for
    channel membership checks.
    """
    telegram_id = int(user_details.get("id") or 0)
    if telegram_id <= 0 or not TOKEN:
        log.error("Central membership verification unavailable: missing user ID or BOT_TOKEN")
        return False
    try:
        result = await asyncio.to_thread(
            telegram_request,
            "getChatMember",
            TOKEN,
            {"chat_id": "@Elior_updates", "user_id": telegram_id}
        )
        status = str((result or {}).get("status", "")).lower()
        return status in ("member", "administrator", "creator") or (
            status == "restricted" and bool((result or {}).get("is_member"))
        )
    except Exception as exc:
        log.warning(
            "BOT WORLD membership relay failed for created bot=%s user=%s: %s",
            user_details.get("created_bot_id"), telegram_id, str(exc)[:180]
        )
        return False


async def child_join_prompt(target, name, context=None):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0)) if context else 0
    with flask_app.app_context():
        settings = child_settings(record_id) if record_id else {}
        developer_required = bool(settings.get("developer_channel_enabled", True))
    rows = []
    if developer_required:
        rows.append([InlineKeyboardButton("📢 Join @Elior_updates", url="https://t.me/Elior_updates")])
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="join:verify")])
    prompt = "Please join our required channel first. After joining, tap I've Joined.\n\n" if developer_required else "Tap I've Joined to continue.\n\n"
    await target.reply_text(
        f"👋 Welcome to {name}!\n\n" + prompt +
        "BOT WORLD will verify your membership and send the result back to this bot.",
        reply_markup=InlineKeyboardMarkup(rows)
    )



def child_channel_settings_markup(record_id, owner_id):
    with flask_app.app_context():
        settings = child_settings(record_id)
        owner = User.query.filter_by(telegram_id=int(owner_id)).first()
        premium = bool(owner and owner.is_premium)
    rows = [
        [InlineKeyboardButton("➕ Add Force Join Channel", callback_data="user:channel_add:force"),
         InlineKeyboardButton("➖ Remove Force Join Channel", callback_data="user:channel_list:force")],
        [InlineKeyboardButton("➕ Add Normal Channel", callback_data="user:channel_add:normal"),
         InlineKeyboardButton("➖ Remove Normal Channel", callback_data="user:channel_list:normal")],
        [InlineKeyboardButton("💳 Add Payment Channel", callback_data="user:channel_add:payment")],
    ]
    if premium:
        rows.insert(0, [InlineKeyboardButton(
            "🔐 Channel Security" + (" 🟢" if settings.get("channel_security_enabled") else " ⚪"),
            callback_data="user:channel_security"
        )])
        if settings.get("developer_channel_enabled", True):
            rows.append([InlineKeyboardButton("➖ Remove Developer Channel", callback_data="user:channel_remove:developer")])
        rows.append([InlineKeyboardButton("➖ Remove Payment Channel", callback_data="user:channel_remove:payment")])
    rows.extend([
        [InlineKeyboardButton("➕ Add WhatsApp Channel", callback_data="user:channel_add:whatsapp"),
         InlineKeyboardButton("➖ Remove WhatsApp Channel", callback_data="user:channel_list:whatsapp")],
        [InlineKeyboardButton("🔢 Set WhatsApp Appearance Count", callback_data="user:channel_add:whatsapp_count")],
        [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")],
    ])
    return InlineKeyboardMarkup(rows)


async def show_child_channel_settings(message, context):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    owner_id = child_admin_id(context)
    with flask_app.app_context():
        settings = child_settings(record_id)
        force = settings.get("force_join_channels", []) or []
        normal = settings.get("normal_channels", []) or []
        payment = settings.get("payment_channel")
        whatsapp = settings.get("whatsapp_channels", []) or []
        appearance = int(settings.get("whatsapp_appearance_count", 1) or 1)
        owner = User.query.filter_by(telegram_id=owner_id).first()
        premium = bool(owner and owner.is_premium)
    summary = [
        "⚙️ CHANNEL SETTINGS",
        "",
        f"🔐 Channel Security: {'ON' if settings.get('channel_security_enabled') else 'OFF'}",
        f"📢 Developer Channel: {'@Elior_updates' if settings.get('developer_channel_enabled', True) else 'Removed'}",
        f"➕ Force Join Channels: {len(force)}",
        f"➕ Normal Channels: {len(normal)}",
        f"💳 Payment Channel: {'Payment Channel' if payment else 'Not set'}",
        f"📱 WhatsApp Channels: {len(whatsapp)}",
        f"🔢 WhatsApp Appearance Count: {appearance}",
    ]
    if not premium:
        summary.append("\n🔒 Premium is required for Channel Security, Remove Developer Channel and Remove Payment Channel.")
    await message.reply_text(
        "\n".join(summary),
        reply_markup=child_channel_settings_markup(record_id, owner_id)
    )


def child_channel_link_ref(value):
    raw = str(value or "").strip()
    if raw.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{5,}", raw):
        return raw
    match = re.fullmatch(r"https?://(?:www\.)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,})/?", raw)
    if match:
        return "@" + match.group(1)
    return None


async def resolve_child_admin_channel(bot, link, require_admin=True):
    chat_ref = child_channel_link_ref(link)
    if not chat_ref:
        raise ValueError("Enter a public Telegram channel link, such as https://t.me/channelname.")
    chat = await bot.get_chat(chat_ref)
    if require_admin:
        me = await bot.get_me()
        try:
            member = await bot.get_chat_member(chat_id=chat.id, user_id=me.id)
        except Exception as exc:
            raise PermissionError("Please add this bot to the channel as an administrator, then try again.") from exc
        if member.status not in ("administrator", "creator"):
            raise PermissionError("Please make this bot an administrator in that channel, then try again.")
        if member.status == "administrator" and getattr(member, "can_post_messages", True) is False:
            raise PermissionError("This bot is an administrator but cannot post messages in that channel. Enable permission to post messages.")
    return {
        "chat_id": int(chat.id),
        "title": str(chat.title or chat.username or chat_ref),
        "username": chat.username,
        "link": f"https://t.me/{chat.username}" if chat.username else str(link).strip(),
    }


async def child_required_channels_ok(bot, record_id, uid):
    with flask_app.app_context():
        settings = child_settings(record_id)
        developer_required = bool(settings.get("developer_channel_enabled", True))
        required = (
            list(settings.get("force_join_channels", []) or [])
            + list(settings.get("normal_channels", []) or [])
            + ([settings["payment_channel"]] if settings.get("payment_channel") else [])
        )
    if developer_required and not await verify_created_bot_member({"id": uid, "created_bot_id": record_id}):
        return False, "developer"
    for channel in required:
        try:
            member = await bot.get_chat_member(chat_id=int(channel["chat_id"]), user_id=int(uid))
            if member.status not in ("member", "administrator", "creator") and not (
                member.status == "restricted" and bool(getattr(member, "is_member", False))
            ):
                return False, channel.get("title", "a required channel")
        except Exception as exc:
            log.warning("Created-bot channel verification failed: bot=%s user=%s channel=%s error=%s",
                        record_id, uid, channel.get("title"), str(exc)[:160])
            return False, channel.get("title", "a required channel")
    return True, None


async def child_join_prompt(target, name, context=None, notice=None):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0)) if context else 0
    with flask_app.app_context():
        settings = child_settings(record_id) if record_id else {}
        developer_required = bool(settings.get("developer_channel_enabled", True))
        force = settings.get("force_join_channels", []) or []
        normal = settings.get("normal_channels", []) or []
        payment = settings.get("payment_channel")
    rows = []
    if developer_required:
        rows.append([InlineKeyboardButton("Developer Channel", url="https://t.me/Elior_updates")])
    for channel in force:
        rows.append([InlineKeyboardButton(str(channel.get("title", "Required Channel"))[:64], url=channel["link"])])
    for channel in normal:
        rows.append([InlineKeyboardButton(str(channel.get("title", "Channel"))[:64], url=channel["link"])])
    if payment:
        rows.append([InlineKeyboardButton(str(payment.get("title", "Payment Channel"))[:64], url=payment["link"])])
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="join:verify")])
    required_intro = "Please join the Developer Channel and all channels listed below, then tap I've Joined." if developer_required else "Please join all channels listed below, then tap I've Joined."
    text = f"👋 Welcome to {name}!\n\n{required_intro}"
    if notice:
        text = notice + "\n\n" + text
    await target.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def child_whatsapp_prompt(target, context):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        settings = child_settings(record_id)
        channels = settings.get("whatsapp_channels", []) or []
        count = max(1, min(20, int(settings.get("whatsapp_appearance_count", 1) or 1)))
    if not channels:
        return False
    seen = int(context.user_data.get("whatsapp_prompt_seen", 0) or 0)
    rows = [
        [InlineKeyboardButton("📱 Open " + str(channel.get("title", "WhatsApp Channel"))[:45], url=channel["link"])]
        for channel in channels
    ]
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data="join:whatsapp_next")])
    await target.reply_text(
        f"📱 WHATSAPP CHANNELS\n\nPlease join the WhatsApp channel(s) below.\n\n"
        f"Step {seen + 1} of {count}. Tap I've Joined to continue.",
        reply_markup=InlineKeyboardMarkup(rows),
        disable_web_page_preview=True
    )
    return True


async def child_security_membership_ok(bot, record_id, uid):
    with flask_app.app_context():
        settings = child_settings(record_id)
        developer_required = bool(settings.get("developer_channel_enabled", True))
        required = list(settings.get("force_join_channels", []) or [])
    if developer_required and not await verify_created_bot_member({"id": uid, "created_bot_id": record_id}):
        return False
    with flask_app.app_context():
        settings = child_settings(record_id)
        required = list(settings.get("force_join_channels", []) or [])
        if settings.get("payment_channel"):
            required.append(settings["payment_channel"])
    for channel in required:
        try:
            member = await bot.get_chat_member(chat_id=int(channel["chat_id"]), user_id=int(uid))
            if member.status not in ("member", "administrator", "creator") and not (
                member.status == "restricted" and bool(getattr(member, "is_member", False))
            ):
                return False
        except Exception as exc:
            log.warning("Channel Security check failed: bot=%s user=%s channel=%s error=%s",
                        record_id, uid, channel.get("title"), str(exc)[:160])
            return False
    return True


async def child_security_gate(update, context):
    uid = update.effective_user.id if update.effective_user else 0
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        settings = child_settings(record_id)
        if not settings.get("channel_security_enabled"):
            return False
        user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
        if not user or not user.referred_by:
            return False
        user_id = user.id
        record = ReferralSecurityRecord.query.filter_by(bot_id=record_id, invitee_id=user_id).first()
        if not record:
            return False
        already_blocked = bool(record.deducted and not record.restored)
    member_ok = await child_security_membership_ok(context.bot, record_id, uid)
    if member_ok and not already_blocked:
        return False
    if not member_ok:
        with flask_app.app_context():
            record = ReferralSecurityRecord.query.filter_by(bot_id=record_id, invitee_id=user_id).with_for_update().first()
            if record and not record.deducted:
                inviter = db.session.get(BotUser, record.inviter_id)
                if inviter:
                    inviter.balance = float(inviter.balance or 0) - float(record.reward_amount or 0)
                    record.deducted = True
                    record.deducted_at = utcnow()
            invitee = db.session.get(BotUser, user_id)
            if invitee:
                invitee.channel_verified = False
            db.session.commit()
    await child_join_prompt(
        update.effective_message or update.callback_query.message,
        context.application.bot_data.get("botworld_name", "this bot"),
        context,
        notice="🔒 CHANNEL SECURITY\n\nYou must rejoin ALL required channels to restore access."
    )
    return True


async def open_created_bot_menu(message, context, telegram_user, referrer_id=None):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    owner_id = child_admin_id(context)
    name = context.application.bot_data.get("botworld_name", "this bot")
    referral_notice = None
    inviter_notice = None
    referral_inviter_id = None
    with flask_app.app_context():
        user, created = child_user(record_id, telegram_user, referrer_id)
        if created:
            settings = child_settings(record_id)
            try:
                welcome_bonus = max(0.0, float(settings.get("welcome_bonus", 0) or 0))
            except (TypeError, ValueError):
                welcome_bonus = 0.0
            if welcome_bonus > 0:
                user.balance = float(user.balance or 0) + welcome_bonus
                db.session.commit()
                welcome_bonus_notice = f"\n\n🎁 Welcome bonus added: {child_money(welcome_bonus)}"
            else:
                welcome_bonus_notice = ""
        else:
            welcome_bonus_notice = ""
        if created and user.referred_by:
            inviter = db.session.get(BotUser, user.referred_by)
            if inviter and inviter.bot_id == record_id and inviter.telegram_id != telegram_user.id:
                settings = child_settings(record_id)
                try:
                    referral_reward = max(0.0, float(settings.get("referral_reward", 0) or 0))
                except (TypeError, ValueError):
                    referral_reward = 0.0
                inviter.balance = float(inviter.balance or 0) + referral_reward
                if settings.get("channel_security_enabled"):
                    security_record = ReferralSecurityRecord.query.filter_by(
                        bot_id=record_id, invitee_id=user.id
                    ).first()
                    if not security_record:
                        db.session.add(ReferralSecurityRecord(
                            bot_id=record_id, invitee_id=user.id, inviter_id=inviter.id,
                            reward_amount=referral_reward
                        ))
                referral_inviter_id = inviter.telegram_id
                db.session.commit()
                inviter_name = inviter.first_name or "User"
                inviter_username = f"@{inviter.username}" if inviter.username else f"ID: {inviter.telegram_id}"
                referral_notice = (
                    f"🎉 YOU JOINED THROUGH A REFERRAL\n\n"
                    f"Invited by: {inviter_name} ({inviter_username})"
                )
                inviter_notice = (
                    f"🎉 NEW REFERRAL JOINED\n\n"
                    f"Name: {telegram_user.full_name or 'User'}\n"
                    f"Username: @{telegram_user.username}" if telegram_user.username else
                    f"🎉 NEW REFERRAL JOINED\n\nName: {telegram_user.full_name or 'User'}\nUsername: Not set"
                )
                inviter_notice += (
                    f"\nUser ID: {telegram_user.id}\n\n"
                    f"+{child_money(referral_reward)} added to your balance.\n"
                    f"New Balance: {child_money(inviter.balance)}"
                )
        is_creator = telegram_user.id == owner_id
        first_admin_notice = is_creator and not user.admin_notice_sent
        if first_admin_notice:
            user.admin_notice_sent = True
            db.session.commit()
    if referral_notice:
        await message.reply_text(referral_notice)
    if inviter_notice and referral_inviter_id:
        try:
            await context.bot.send_message(chat_id=referral_inviter_id, text=inviter_notice)
        except Exception as exc:
            log.warning("Could not notify referrer %s about new referral: %s", referral_inviter_id, str(exc)[:180])
    if first_admin_notice:
        await message.reply_text(
            f"👑 You have been set as the admin of {name}.\n\n"
            "You can use this bot like a normal user. Send /admin whenever you want to open the admin panel.\n"
            "This one-time notice will not appear again."
        )
    await child_menu(message, name, first_visit=created, welcome_bonus_notice=welcome_bonus_notice, record_id=record_id, telegram_user=telegram_user, context=context)




PREMIUM_EXPIRED_NOTICE = "Your Premium has expired."


def premium_lifecycle_for_bot(record_id):
    config = BotConfiguration.query.filter_by(bot_id=record_id).first()
    settings = dict(config.settings or {}) if config else {}
    lifecycle = dict(settings.get("_bw_lifecycle") or {})
    return lifecycle


def apply_premium_expiry_resets(reason="expired"):
    """Snapshot only configured Premium-created bots when the owner's Premium ends."""
    changed = []
    with flask_app.app_context():
        records = CreatedBot.query.filter_by(deleted=False).all()
        for record in records:
            owner = db.session.get(User, record.owner_id)
            config = BotConfiguration.query.filter_by(bot_id=record.id).first()
            if not owner or not config:
                continue
            settings = dict(config.settings or {})
            lifecycle = dict(settings.get("_bw_lifecycle") or {})
            if not lifecycle.get("created_with_premium") or lifecycle.get("expired"):
                continue
            if owner.is_premium:
                continue
            backup = {key: value for key, value in settings.items() if key != "_bw_lifecycle"}
            configured = bool(backup)
            config.settings = {
                "_bw_lifecycle": {
                    "created_with_premium": True,
                    "expired": True,
                    "expiry_reason": str(reason or "expired"),
                    "expired_at": utcnow().isoformat(),
                    "configured_before_expiry": configured,
                    "backup": backup if configured else None,
                    "notice_sent_to": [],
                    "notice_completed": False
                }
            }
            changed.append(record.id)
        if changed:
            db.session.commit()
    return changed


async def notify_premium_expiry_to_bot_users(record_id, child):
    """Notify only the bot owner; ordinary bot users are not sent owner billing notices."""
    with flask_app.app_context():
        config = BotConfiguration.query.filter_by(bot_id=record_id).first()
        record = db.session.get(CreatedBot, record_id)
        owner = db.session.get(User, record.owner_id) if record else None
        if not config or not owner:
            return
        settings = dict(config.settings or {})
        lifecycle = dict(settings.get("_bw_lifecycle") or {})
        if not lifecycle.get("expired") or lifecycle.get("notice_completed"):
            return
        owner_id = int(owner.telegram_id)
        sent_to = {int(value) for value in lifecycle.get("notice_sent_to", [])}
        configured = bool(lifecycle.get("configured_before_expiry") and lifecycle.get("backup"))
        bot_username = record.username or "your bot"
    if owner_id not in sent_to:
        if configured:
            notice = (
                "⚠️ PREMIUM EXPIRED\n\n"
                f"Your Premium has expired for @{bot_username}. Your configured settings have been reset to Free defaults.\n\n"
                "You can reconfigure the bot, or purchase Premium again and use Return Data to restore the saved configuration."
            )
        else:
            notice = "Your Premium has expired."
        try:
            await child.bot.send_message(chat_id=owner_id, text=notice)
            sent_to.add(owner_id)
        except Exception as exc:
            log.warning("Premium expiry notice failed: bot=%s owner=%s error=%s",
                        record_id, owner_id, str(exc)[:160])
    with flask_app.app_context():
        config = BotConfiguration.query.filter_by(bot_id=record_id).first()
        if config:
            settings = dict(config.settings or {})
            lifecycle = dict(settings.get("_bw_lifecycle") or {})
            lifecycle["notice_sent_to"] = sorted(sent_to)
            lifecycle["notice_completed"] = owner_id in sent_to
            settings["_bw_lifecycle"] = lifecycle
            config.settings = settings
            db.session.commit()


async def premium_expiry_monitor(application):
    """Reconcile newly connected bots and deliver Premium lifecycle notices."""
    while True:
        try:
            await asyncio.sleep(30)
            changed = apply_premium_expiry_resets()

            # The dashboard and Telegram polling process run separately. A bot
            # reconnected through the dashboard must therefore be picked up
            # from PostgreSQL without requiring a service restart.
            with flask_app.app_context():
                active_ids = [
                    row.id for row in CreatedBot.query.filter_by(
                        active=True, deleted=False
                    ).order_by(CreatedBot.id.asc()).all()
                ]
            for record_id in active_ids:
                if int(record_id) in MANAGED_BOTS:
                    continue
                try:
                    child = await start_managed_bot(int(record_id))
                    log.info("Reconnected bot runtime restored: record=%s", record_id)
                except Exception as exc:
                    if is_revoked_bot_token_error(exc):
                        await disconnect_created_bot(int(record_id), reason=str(exc))
                    else:
                        log.warning(
                            "Newly connected bot is not ready yet; will retry: record=%s error=%s",
                            record_id, str(exc)[:200]
                        )

            with flask_app.app_context():
                pending_ids = [
                    row.id for row in CreatedBot.query.filter_by(deleted=False).all()
                    if (premium_lifecycle_for_bot(row.id).get("expired")
                        and not premium_lifecycle_for_bot(row.id).get("notice_completed"))
                ]
            for record_id in sorted(set(changed + pending_ids)):
                child = MANAGED_BOTS.get(int(record_id))
                if child:
                    await notify_premium_expiry_to_bot_users(record_id, child)
                if record_id in changed:
                    log.info("Premium expired; bot settings were snapshotted and downgraded: bot=%s", record_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Premium expiry monitor failed")


async def show_premium_return_prompt(message, context):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    owner_id = child_admin_id(context)
    with flask_app.app_context():
        owner = User.query.filter_by(telegram_id=owner_id).first()
        lifecycle = premium_lifecycle_for_bot(record_id)
        eligible = bool(lifecycle.get("created_with_premium") and lifecycle.get("expired")
                        and lifecycle.get("configured_before_expiry") and isinstance(lifecycle.get("backup"), dict))
        premium = bool(owner and owner.is_premium)
    if not eligible:
        await message.reply_text("Return Data is not available for this bot.")
        return
    if not premium:
        await message.reply_text(PREMIUM_EXPIRED_NOTICE)
        return
    await message.reply_text(
        "♻️ PREMIUM DATA RECOVERY\n\n"
        "Your previous Premium configuration is available. "
        "Do you want to restore every saved setting from before Premium expired?",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Return Data", callback_data="user:premium_return:confirm"),
            InlineKeyboardButton("❌ Cancel", callback_data="user:premium_return:cancel")
        ]])
    )


async def restore_premium_bot_data(query, context):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    owner_id = query.from_user.id
    with flask_app.app_context():
        owner = User.query.filter_by(telegram_id=owner_id).first()
        config = BotConfiguration.query.filter_by(bot_id=record_id).first()
        settings = dict(config.settings or {}) if config else {}
        lifecycle = dict(settings.get("_bw_lifecycle") or {})
        if owner_id != child_admin_id(context) or not owner or not owner.is_premium:
            return False, "Only this bot's owner with an active Premium subscription can return its data."
        if (not lifecycle.get("created_with_premium") or not lifecycle.get("expired")
                or not lifecycle.get("configured_before_expiry")):
            return False, "This bot has no eligible configured Premium backup to restore."
        backup = lifecycle.get("backup")
        if not isinstance(backup, dict):
            return False, "The saved Premium configuration could not be found."
        restored = dict(backup)
        restored["_bw_lifecycle"] = {
            "created_with_premium": True,
            "expired": False,
            "backup": None,
            "restored_at": utcnow().isoformat()
        }
        config.settings = restored
        db.session.commit()
    return True, "✅ All saved Premium settings have been restored. Your bot is active with its previous configuration."


async def managed_bot_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    if update.effective_user.id != child_admin_id(context):
        with flask_app.app_context():
            runtime_settings = child_settings(record_id)
        if runtime_settings.get("bot_active", True) is False:
            await update.effective_message.reply_text("This bot is currently stopped by its owner.")
            return
    name = context.application.bot_data.get("botworld_name", "this bot")
    referrer_id = None
    if context.args:
        match = re.fullmatch(r"ref_(\d{3,20})", context.args[0].strip())
        if match:
            referrer_id = int(match.group(1))
    telegram_user = update.effective_user
    with flask_app.app_context():
        lifecycle = premium_lifecycle_for_bot(record_id)
        owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
        owner_can_restore = bool(owner and owner.is_premium and lifecycle.get("expired")
                                 and lifecycle.get("created_with_premium") and lifecycle.get("configured_before_expiry")
                                 and isinstance(lifecycle.get("backup"), dict))
    # /start is only the channel-list entry point for every user,
    # including returning users and the bot owner. It never opens the menu.
    with flask_app.app_context():
        existing_user = BotUser.query.filter_by(
            bot_id=record_id, telegram_id=telegram_user.id
        ).first()
    context.user_data["pending_referrer_id"] = None if existing_user else referrer_id
    context.user_data.pop("pending_whatsapp_referrer_id", None)
    context.user_data.pop("whatsapp_prompt_seen", None)
    await child_join_prompt(update.effective_message, name, context)


async def child_continue_after_join(message, context, telegram_user, referrer_id=None):
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    with flask_app.app_context():
        settings = child_settings(record_id)
        verification_enabled = settings.get("verification_enabled", False) is True
        existing_user = BotUser.query.filter_by(
            bot_id=record_id, telegram_id=int(telegram_user.id)
        ).first()
        identity_already_verified = bool(existing_user and existing_user.identity_verified)
    # Identity verification is a one-time step. Returning verified users still
    # pass the channel and WhatsApp join flow, but never receive another ticket.
    if not verification_enabled or identity_already_verified:
        await open_created_bot_menu(message, context, telegram_user, referrer_id)
        return
    ticket = secrets.token_urlsafe(32)
    ticket_hash = hashlib.sha256(ticket.encode()).hexdigest()
    with flask_app.app_context():
        db.session.add(MiniAppVerificationSession(
            ticket_hash=ticket_hash, bot_id=record_id,
            telegram_id=int(telegram_user.id),
            referrer_id=int(referrer_id) if referrer_id else None,
            expires_at=utcnow() + timedelta(minutes=10)
        ))
        db.session.commit()
    base_url = (MINI_APP_URL or "https://botworld.go.altare.global").strip().rstrip("/")
    if base_url.endswith("/miniapp"):
        base_url = base_url[:-8]
    verify_url = base_url + "/miniapp/verify/" + ticket
    rows = [[InlineKeyboardButton("🔐 Verify Your Account", web_app=WebAppInfo(url=verify_url))]]
    await message.reply_text(
        "🔐 ACCOUNT VERIFICATION\n\n"
        "Your required Telegram channel membership and WhatsApp channel appearances are complete. "
        "Tap Verify Your Account to confirm the Telegram account that opened this bot. "
        "The link expires in 10 minutes.",
        reply_markup=InlineKeyboardMarkup(rows), disable_web_page_preview=True
    )


async def child_join_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    child_set_currency_context(record_id)
    if query.from_user.id != child_admin_id(context):
        with flask_app.app_context():
            runtime_settings = child_settings(record_id)
        if runtime_settings.get("bot_active", True) is False:
            await query.message.reply_text("This bot is currently stopped by its owner.")
            return
    if (query.data or "").startswith("join:verified:"):
        ticket = (query.data or "").split(":", 2)[2]
        ticket_hash = hashlib.sha256(ticket.encode()).hexdigest()
        referrer_id = None
        valid = False
        with flask_app.app_context():
            session = MiniAppVerificationSession.query.filter_by(
                ticket_hash=ticket_hash, bot_id=record_id,
                telegram_id=int(query.from_user.id)
            ).with_for_update().first()
            now = utcnow()
            if session and session.verified_at and not session.completed_at and session.expires_at > now:
                session.completed_at = now
                referrer_id = session.referrer_id
                db.session.commit()
                valid = True
        if not valid:
            await query.message.reply_text("❌ This verification confirmation has expired or was already used. Please restart verification.")
            return
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=int(query.from_user.id)).first()
            if user:
                user.identity_verified = True
                db.session.commit()
        await open_created_bot_menu(query.message, context, query.from_user, referrer_id)
        return
    if (query.data or "") == "join:whatsapp_next":
        record_id = int(context.application.bot_data.get("botworld_record_id", 0))
        with flask_app.app_context():
            settings = child_settings(record_id)
            channels = settings.get("whatsapp_channels", []) or []
            count = max(1, min(20, int(settings.get("whatsapp_appearance_count", 1) or 1)))
        if channels:
            seen = int(context.user_data.get("whatsapp_prompt_seen", 0) or 0) + 1
            context.user_data["whatsapp_prompt_seen"] = seen
            if seen < count:
                await child_whatsapp_prompt(query.message, context)
                return
        context.user_data.pop("whatsapp_prompt_seen", None)
        referrer_id = context.user_data.pop("pending_whatsapp_referrer_id", None)
        await child_continue_after_join(query.message, context, query.from_user, referrer_id)
        return
    telegram_user = query.from_user
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    relay_details = {
        "id": telegram_user.id,
        "username": telegram_user.username,
        "first_name": telegram_user.first_name,
        "created_bot_id": record_id,
        "created_bot_username": context.application.bot.username,
    }
    ok, missing = await child_required_channels_ok(context.bot, record_id, telegram_user.id)
    if ok:
        with flask_app.app_context():
            settings = child_settings(record_id)
            if settings.get("channel_security_enabled"):
                security_ok = await child_security_membership_ok(context.bot, record_id, telegram_user.id)
                if not security_ok:
                    ok, missing = False, "a protected channel"
                else:
                    invitee = BotUser.query.filter_by(bot_id=record_id, telegram_id=telegram_user.id).first()
                    if invitee:
                        security_record = ReferralSecurityRecord.query.filter_by(
                            bot_id=record_id, invitee_id=invitee.id
                        ).with_for_update().first()
                        if security_record and security_record.deducted and not security_record.restored:
                            inviter = db.session.get(BotUser, security_record.inviter_id)
                            if inviter:
                                inviter.balance = float(inviter.balance or 0) + float(security_record.reward_amount or 0)
                            security_record.restored = True
                            security_record.restored_at = utcnow()
                        invitee.channel_verified = True
                        db.session.commit()
    if not ok:
        await child_join_prompt(
            query.message,
            context.application.bot_data.get("botworld_name", "this bot"),
            context,
            notice=f"❌ Membership not verified for {missing}. Please join the listed channels."
        )
        return
    try:
        await query.edit_message_text("✅ Required channel membership verified.")
    except Exception:
        pass
    if await child_whatsapp_prompt(query.message, context):
        context.user_data["pending_whatsapp_referrer_id"] = context.user_data.pop("pending_referrer_id", None)
        return
    await child_continue_after_join(
        query.message, context, telegram_user,
        context.user_data.pop("pending_referrer_id", None)
    )


async def managed_bot_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    context.user_data.pop("child_state", None)
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    telegram_user = update.effective_user
    relay_details = {
        "id": telegram_user.id,
        "username": telegram_user.username,
        "first_name": telegram_user.first_name,
        "created_bot_id": record_id,
        "created_bot_username": context.application.bot.username,
    }
    if not await verify_created_bot_member(relay_details):
        await child_join_prompt(update.effective_message, context.application.bot_data.get("botworld_name", "this bot"), context)
        return
    if not child_admin_allowed(context, telegram_user.id, "__any__"):
        await update.effective_message.reply_text("⛔ This command is reserved for the bot owner and admins.")
        return
    with flask_app.app_context():
        record = db.session.get(CreatedBot, record_id)
        active = bool(record and record.active and not record.deleted)
        name = record.name if record else "Bot"
        username = record.username if record else ""
    if not active:
        await update.effective_message.reply_text("⚠️ This bot is currently inactive.")
        return
    with flask_app.app_context():
        lifecycle = premium_lifecycle_for_bot(record_id)
        owner = User.query.filter_by(telegram_id=telegram_user.id).first()
        can_restore = bool(owner and owner.is_premium and lifecycle.get("expired")
                           and lifecycle.get("created_with_premium") and lifecycle.get("configured_before_expiry")
                           and isinstance(lifecycle.get("backup"), dict))
    await update.effective_message.reply_text(
        f"👑 Welcome to the Admin Panel, @{username}!\n\n"
        "Kindly choose what you'd like to change or edit.",
        reply_markup=child_admin_panel_keyboard(context, telegram_user.id)
    )


async def child_bonus_countdown(bot, chat_id, message_id, expiry):
    try:
        while True:
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            remaining = max(0, int((expiry - utcnow()).total_seconds()))
            if remaining <= 0:
                await bot.edit_message_text(
                    "🎁 BONUS AVAILABLE\n\nYour 24-hour cooldown has ended. You can claim again.",
                    chat_id=chat_id, message_id=message_id,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Claim Bonus", callback_data="user:bonus")]])
                )
                return
            days, rem = divmod(remaining, 86400)
            hours, rem = divmod(rem, 3600)
            minutes, seconds = divmod(rem, 60)
            label = f"{days}d {hours:02}h {minutes:02}m {seconds:02}s" if days else f"{hours:02}h {minutes:02}m {seconds:02}s"
            try:
                await bot.edit_message_text(
                    f"🎁 BONUS ALREADY CLAIMED\n\n⏳ You can try again in: {label}",
                    chat_id=chat_id, message_id=message_id
                )
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    log.debug("Bonus countdown update: %s", exc)
            await asyncio.sleep(1)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Bonus countdown stopped")


async def child_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    child_set_currency_context(record_id)
    uid = q.from_user.id
    data = q.data or ""
    with flask_app.app_context():
        runtime_settings = child_settings(record_id)
    if uid != child_admin_id(context) and runtime_settings.get("bot_active", True) is False:
        await q.message.reply_text("This bot is currently stopped by its owner.")
        return
    if uid != child_admin_id(context) and runtime_settings.get("verification_enabled", False) is True and runtime_settings.get("allow_unverified_users", False) is not True:
        with flask_app.app_context():
            identity_user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
        if identity_user and not identity_user.identity_verified:
            await q.message.reply_text("🔐 Account verification is required. Send /start and complete the verification step.")
            return
    if data.startswith("user:withdraw") and runtime_settings.get("withdrawal_enabled", True) is False:
        await q.message.reply_text("Withdrawals are currently turned off.")
        return

    if data.startswith("user:config:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can use Configuration.", show_alert=True)
            return
        with flask_app.app_context():
            config_owner = User.query.filter_by(telegram_id=uid).first()
            config_premium = bool(config_owner and config_owner.is_premium)
        if not config_premium:
            await q.answer("Configuration is available to Premium users only.", show_alert=True)
            return

    if data.startswith("user:admin_manage:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can manage admins.", show_alert=True)
            return
        action_parts = data.split(":")
        action = action_parts[2] if len(action_parts) > 2 else "open"
        with flask_app.app_context():
            owner_user = User.query.filter_by(telegram_id=uid).first()
            premium_owner = bool(owner_user and owner_user.is_premium)
            admins_now = BotAdmin.query.filter_by(bot_id=record_id).order_by(BotAdmin.created_at.asc()).all()
        if action == "open":
            if context.user_data.get("child_state") == "admin_add_id":
                context.user_data.pop("child_state", None)
            await q.message.reply_text("👥 ADMIN MANAGEMENT\n\nManage people who can access this bot's Admin Panel.",
                reply_markup=child_admin_management_keyboard(premium_owner)); return
        if action == "add":
            context.user_data["child_state"] = "admin_add_id"
            await q.message.reply_text(
                "➕ ADD ADMIN\n\nEnter the Telegram user ID. The user must have started this bot first.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Admin Management", callback_data="user:admin_manage:open")]])
            )
            return
        if action == "remove" and len(action_parts) == 3:
            rows = []
            for admin in admins_now:
                with flask_app.app_context():
                    user_row = BotUser.query.filter_by(bot_id=record_id, telegram_id=admin.telegram_id).first()
                    display_name = (user_row.first_name if user_row else None) or (("@"+user_row.username) if user_row and user_row.username else "User")
                rows.append([InlineKeyboardButton("👤 "+display_name, callback_data="user:admin_manage:noop"),
                             InlineKeyboardButton("➖ Remove", callback_data=f"user:admin_manage:remove:{admin.telegram_id}")])
            if not admins_now:
                rows.append([InlineKeyboardButton("No admins have been added", callback_data="user:admin_manage:noop")])
            rows.append([InlineKeyboardButton("⬅️ Admin Management", callback_data="user:admin_manage:open")])
            await q.message.reply_text("➖ REMOVE ADMIN\n\nChoose an admin by name:", reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "noop": return
        if action == "remove" and len(action_parts) == 4 and action_parts[3].isdigit():
            target_id = int(action_parts[3])
            with flask_app.app_context():
                target = BotAdmin.query.filter_by(bot_id=record_id, telegram_id=target_id).first()
                if target:
                    db.session.delete(target); db.session.commit()
            await q.message.reply_text("✅ Admin removed." if target else "That admin was not found.")
            await q.message.reply_text("👥 ADMIN MANAGEMENT", reply_markup=child_admin_management_keyboard(premium_owner))
            return
        if action == "current":
            sections=[]
            for admin in admins_now:
                with flask_app.app_context():
                    user_row=BotUser.query.filter_by(bot_id=record_id,telegram_id=admin.telegram_id).first()
                name=(user_row.first_name if user_row else None) or ((("@"+user_row.username) if user_row and user_row.username else "User"))
                added=admin.created_at
                if added and added.tzinfo: added=added.astimezone(timezone(timedelta(hours=1)))
                sections.append(f"👤 {name}\n🆔 User ID: {admin.telegram_id}\n🕒 Added: {added.strftime('%d %B %Y, %I:%M %p') if added else 'Not available'}")
            await q.message.reply_text("👥 CURRENT ADMINS\n\n"+("\n\n────────────\n\n".join(sections) if sections else "No admins have been added."),reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Admin Management",callback_data="user:admin_manage:open")]]))
            return
        if action == "history":
            rows=[]
            for admin in admins_now:
                with flask_app.app_context():
                    user_row=BotUser.query.filter_by(bot_id=record_id,telegram_id=admin.telegram_id).first()
                    has_logs=AdminActionLog.query.filter_by(bot_id=record_id,admin_telegram_id=admin.telegram_id).count()>0
                if not has_logs: continue
                name=(user_row.first_name if user_row else None) or (("@"+user_row.username) if user_row and user_row.username else "User")
                rows.append([InlineKeyboardButton("👤 "+name,callback_data=f"user:admin_manage:history_user:{admin.telegram_id}")])
            rows.append([InlineKeyboardButton("⬅️ Admin Management",callback_data="user:admin_manage:open")])
            await q.message.reply_text("📜 ADMIN HISTORY\n\nChoose an admin to view their Admin Panel activity.",reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "history_user" and len(action_parts)==4 and action_parts[3].isdigit():
            target_id=int(action_parts[3])
            with flask_app.app_context():
                user_row=BotUser.query.filter_by(bot_id=record_id,telegram_id=target_id).first()
                logs=AdminActionLog.query.filter_by(bot_id=record_id,admin_telegram_id=target_id).order_by(AdminActionLog.created_at.desc()).limit(50).all()
            name=(user_row.first_name if user_row else None) or (("@"+user_row.username) if user_row and user_row.username else "User")
            lines=[]
            for item in logs:
                stamp=item.created_at
                if stamp and stamp.tzinfo: stamp=stamp.astimezone(timezone(timedelta(hours=1)))
                lines.append(f"• {item.action}\n  {stamp.strftime('%d %b %Y, %I:%M %p') if stamp else 'Time unavailable'}")
            await q.message.reply_text(f"📜 ADMIN ACTIVITY\n\n👤 {name}\n🆔 {target_id}\n\n"+("\n\n".join(lines) if lines else "No activity recorded."),reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Admin History",callback_data="user:admin_manage:history")]]))
            return
        if action == "permissions":
            if not premium_owner:
                await q.answer("Set Admin Permission is available to Premium users only.",show_alert=True); return
            if not admins_now:
                await q.message.reply_text("Add at least one admin before setting permissions."); return
            await q.message.reply_text("🔐 SET ADMIN PERMISSION\n\nWho should these permissions apply to?",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("👥 All Admins",callback_data="user:admin_manage:scope:all")],
                    [InlineKeyboardButton("👤 Particular Admins",callback_data="user:admin_manage:scope:particular")],
                    [InlineKeyboardButton("⬅️ Admin Management",callback_data="user:admin_manage:open")]]))
            return
        if action == "scope" and len(action_parts)==4:
            if not premium_owner: return
            if action_parts[3]=="all":
                context.user_data["admin_permission_targets"]=[int(a.telegram_id) for a in admins_now]
                context.user_data["admin_permission_page"]="panel"
                await q.message.reply_text("ADMIN PANEL PERMISSIONS\n\nTap each item to switch between Allow and Deny.",
                    reply_markup=child_admin_permission_keyboard(context,"panel")); return
            if action_parts[3]=="particular":
                context.user_data["admin_permission_targets"]=[]
                rows=[]
                for admin in admins_now:
                    with flask_app.app_context():
                        user_row=BotUser.query.filter_by(bot_id=record_id,telegram_id=admin.telegram_id).first()
                    name=(user_row.first_name if user_row else None) or (("@"+user_row.username) if user_row and user_row.username else "User")
                    rows.append([InlineKeyboardButton("☑️ "+name if int(admin.telegram_id) in context.user_data["admin_permission_targets"] else "Choose · "+name,
                                                      callback_data=f"user:admin_manage:pick:{admin.telegram_id}")])
                rows.append([InlineKeyboardButton("✅ Done",callback_data="user:admin_manage:pick_done")])
                rows.append([InlineKeyboardButton("⬅️ Back",callback_data="user:admin_manage:permissions")])
                await q.message.reply_text("Choose one or more admins. You can select as many as needed.",reply_markup=InlineKeyboardMarkup(rows)); return
        if action == "pick" and len(action_parts)==4 and action_parts[3].isdigit():
            selected=list(context.user_data.get("admin_permission_targets",[])); target_id=int(action_parts[3])
            if target_id in selected: selected.remove(target_id)
            else: selected.append(target_id)
            context.user_data["admin_permission_targets"]=selected
            with flask_app.app_context(): admins_now=BotAdmin.query.filter_by(bot_id=record_id).order_by(BotAdmin.created_at.asc()).all()
            rows=[]
            for admin in admins_now:
                with flask_app.app_context(): user_row=BotUser.query.filter_by(bot_id=record_id,telegram_id=admin.telegram_id).first()
                name=(user_row.first_name if user_row else None) or (("@"+user_row.username) if user_row and user_row.username else "User")
                rows.append([InlineKeyboardButton(("✅ " if int(admin.telegram_id) in selected else "Choose · ")+name,callback_data=f"user:admin_manage:pick:{admin.telegram_id}")])
            rows += [[InlineKeyboardButton("✅ Done",callback_data="user:admin_manage:pick_done")],[InlineKeyboardButton("⬅️ Back",callback_data="user:admin_manage:permissions")]]
            await q.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(rows)); return
        if action == "pick_done":
            if not context.user_data.get("admin_permission_targets"):
                await q.answer("Choose at least one admin.",show_alert=True); return
            context.user_data["admin_permission_page"]="panel"
            await q.message.reply_text("ADMIN PANEL PERMISSIONS\n\nTap each item to switch between Allow and Deny.",
                reply_markup=child_admin_permission_keyboard(context,"panel")); return
        if action == "perm_toggle" and len(action_parts)==5:
            page,key=action_parts[3],action_parts[4]
            valid={k for k,_ in ADMIN_PERMISSION_LABELS}
            if key not in valid: return
            selected=list(context.user_data.get("admin_permission_targets",[]))
            with flask_app.app_context():
                admins=BotAdmin.query.filter(BotAdmin.bot_id==record_id,BotAdmin.telegram_id.in_(selected)).all()
                all_allowed=bool(admins) and all(bool((a.permissions or {}).get(key)) for a in admins)
                for admin in admins:
                    values=dict(admin.permissions or {}); values[key]=not all_allowed; admin.permissions=values
                db.session.commit()
            await q.message.edit_reply_markup(reply_markup=child_admin_permission_keyboard(context,page)); return
        if action == "perm_next":
            context.user_data["admin_permission_page"]="channels"
            await q.message.reply_text("CHANNEL SETTINGS PERMISSIONS\n\nSet access to each channel-management feature.",
                reply_markup=child_admin_permission_keyboard(context,"channels")); return
        if action == "perm_back":
            await q.message.reply_text("ADMIN PANEL PERMISSIONS",reply_markup=child_admin_permission_keyboard(context,"panel")); return
        if action == "perm_save":
            context.user_data.pop("admin_permission_targets",None); context.user_data.pop("admin_permission_page",None)
            await q.message.reply_text("✅ Admin permissions saved.",reply_markup=child_admin_management_keyboard(premium_owner)); return
        await q.answer("That admin-management action is unavailable.",show_alert=True)
        return

    if uid != child_admin_id(context):
        permission_key = child_admin_permission_for_callback(data)
        if permission_key and not child_admin_allowed(context, uid, permission_key):
            await q.answer("You do not have permission to use this Admin Panel feature.", show_alert=True)
            return
        if permission_key:
            await child_admin_log(context, uid, data.replace("user:", "").replace(":", " ").replace("_", " ").title())

    if data.startswith("user:premium_return:"):
        if uid != child_admin_id(context):
            await q.answer("Only this bot's owner can return its data.", show_alert=True)
            return
        if data == "user:premium_return:ask":
            await show_premium_return_prompt(q.message, context)
            return
        if data == "user:premium_return:cancel":
            await q.edit_message_text("Data recovery cancelled. Your Free-user settings remain active.")
            return
        if data == "user:premium_return:confirm":
            ok, message = await restore_premium_bot_data(q, context)
            await q.edit_message_text(message)
            if ok:
                await q.message.reply_text(
                    "👑 Welcome back to the Admin Panel. Your previous Premium configuration is restored.",
                    reply_markup=child_admin_panel_keyboard(context, uid)
                )
            return

    if data.startswith("user:") and await child_security_gate(update, context):
        return

    if data == "user:admin_home":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        with flask_app.app_context():
            lifecycle_home = premium_lifecycle_for_bot(record_id)
            owner_home = User.query.filter_by(telegram_id=uid).first()
            can_return_home = bool(owner_home and owner_home.is_premium and lifecycle_home.get("expired")
                                   and lifecycle_home.get("created_with_premium") and lifecycle_home.get("configured_before_expiry")
                                   and isinstance(lifecycle_home.get("backup"), dict))
        await q.message.reply_text(
            f"👑 Welcome to the Admin Panel, @{context.application.bot.username}!\n\nKindly choose what you'd like to change or edit.",
            reply_markup=child_admin_panel_keyboard(context, uid)
        )
        return

    if data == "user:admin_config":
        if uid != child_admin_id(context):
            await q.answer("Configuration is available to the bot owner only.", show_alert=True)
            return
        with flask_app.app_context():
            owner = User.query.filter_by(telegram_id=uid).first()
            premium = bool(owner and owner.is_premium)
        if not premium:
            await q.answer("Configuration is available to Premium users only.", show_alert=True)
            return
        context.user_data["child_state"] = None
        with flask_app.app_context():
            main_menu_settings = child_settings(record_id)
        await q.message.reply_text(
            "↻ Your normal Main Menu is restored below.",
            reply_markup=child_user_keyboard(main_menu_settings)
        )
        await q.message.reply_text(
            "⚙️ CONFIGURATION\n\nWhat would you like to configure?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🏠 Main Menu", callback_data="user:config:menu:root")],
                [InlineKeyboardButton("💳 Payment Watermark", callback_data="user:config:watermark")],
                [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
            ])
        )
        return

    if data == "user:config:menu:root":
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can configure the menu.", show_alert=True); return
        with flask_app.app_context():
            settings = child_settings(record_id)
        kind = "keypad"
        context.user_data["child_state"] = None
        await q.message.reply_text(
            "🏠 MAIN MENU CONFIGURATION\n\nChoose an item to edit. Removed items are marked ❌ and can be added back.",
            reply_markup=child_config_items_keyboard(settings, kind)
        )
        return

    if data in ("user:config:menu:keypad", "user:config:menu:inline"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can configure the menu.", show_alert=True); return
        with flask_app.app_context():
            settings = child_settings(record_id)
        kind = "keypad"
        context.user_data["child_state"] = None
        await q.message.reply_text(
            "🏠 MAIN MENU CONFIGURATION\n\nChoose an item to edit. Removed items are marked ❌ and can be added back.",
            reply_markup=child_config_items_keyboard(settings, kind)
        )
        return

    if data.startswith("user:config:item:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can configure the menu.", show_alert=True); return
        _, _, _, kind, key = data.split(":", 4)
        if key not in CHILD_MENU_ITEMS or kind not in ("keypad", "inline"):
            await q.answer("Invalid menu item.", show_alert=True); return
        with flask_app.app_context():
            settings = child_settings(record_id)
        context.user_data["child_state"] = None
        await q.message.reply_text(
            f"⚙️ {child_config_item_label(settings, key, kind)}\n\nWhat would you like to do?",
            reply_markup=child_config_item_action_keyboard(settings, kind, key)
        )
        return

    if data.startswith("user:config:toggle:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can change menu items.", show_alert=True); return
        _, _, _, kind, key = data.split(":", 4)
        kind = "keypad"
        if key not in CHILD_MENU_ITEMS: return
        field = "removed_menu_items"
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
            settings = dict(config.settings or {})
            removed = set(settings.get(field) or [])
            if key in removed: removed.remove(key); action = "added"
            else: removed.add(key); action = "removed"
            settings[field] = sorted(removed); config.settings = settings; db.session.commit()
            style = settings.get("menu_style", "keypad")
        context.user_data["child_state"] = None
        await q.message.reply_text("↻ Main Menu refreshed.", reply_markup=child_user_keyboard(settings))
        await q.message.reply_text(
            f"✅ Menu item {action}. Choose another item to edit.",
            reply_markup=child_config_items_keyboard(settings, "keypad")
        )
        return

    if data.startswith("user:config:rename:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can rename menu items.", show_alert=True); return
        _, _, _, kind, key = data.split(":", 4)
        kind = "keypad"
        if key not in CHILD_MENU_ITEMS: return
        context.user_data["child_state"] = f"config_rename:{kind}:{key}"
        with flask_app.app_context():
            style = child_settings(record_id).get("menu_style", "keypad")
        back_markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"user:config:item:{kind}:{key}")]])
        await q.message.reply_text(
            "✏️ RENAME MENU ITEM\n\nEnter the new name (maximum 48 characters).",
            reply_markup=back_markup
        )
        return

    if data.startswith("user:config:remove:"):
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can remove menu items.", show_alert=True); return
        _, _, _, kind, key = data.split(":", 4)
        field = "removed_menu_items" if kind == "keypad" else "removed_inline_menu_items"
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
            settings = dict(config.settings or {}); removed = set(settings.get(field) or []); removed.add(key)
            settings[field] = sorted(removed); config.settings = settings; db.session.commit()
        await q.message.reply_text("✅ Menu item removed.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Menu Items", callback_data=f"user:config:menu:{kind}")]]))
        return

    if data == "user:config:watermark":
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can change the payment watermark.", show_alert=True); return
        with flask_app.app_context(): settings = child_settings(record_id)
        current = "Removed" if settings.get("payment_watermark_removed") else str(settings.get("payment_watermark_username") or "@Bot_worldx_bot")
        with flask_app.app_context():
            style = child_settings(record_id).get("menu_style", "keypad")
        context.user_data["child_state"] = "config_watermark_menu" if style == "keypad" else None
        await q.message.reply_text(
            f"💳 PAYMENT WATERMARK\n\nCurrent watermark: {current}",
            reply_markup=child_config_watermark_keyboard(style)
        )
        return

    if data == "user:config:watermark:set":
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can change the payment watermark.", show_alert=True); return
        context.user_data["child_state"] = "config_watermark_username"
        with flask_app.app_context():
            style = child_settings(record_id).get("menu_style", "keypad")
        back_markup = (InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="user:config:watermark")]])
                       if style == "inline" else ReplyKeyboardMarkup([["⬅️ Back"]], resize_keyboard=True, is_persistent=True))
        await q.message.reply_text(
            "Enter the username to show after Created By (for example @YourBotUsername).",
            reply_markup=back_markup
        )
        return

    if data == "user:config:watermark:remove":
        if uid != child_admin_id(context):
            await q.answer("Only the bot owner can change the payment watermark.", show_alert=True); return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
            settings = dict(config.settings or {}); settings["payment_watermark_removed"] = True
            settings.pop("payment_watermark_username", None); config.settings = settings; db.session.commit()
        with flask_app.app_context():
            style = child_settings(record_id).get("menu_style", "keypad")
        context.user_data["child_state"] = "config_watermark_menu" if style == "keypad" else None
        await q.message.reply_text("✅ Payment watermark removed. The Created By line will no longer appear.", reply_markup=child_config_watermark_keyboard(style))
        return

    if data == "user:admin_font":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only the bot owner can change the menu style.", show_alert=True)
            return
        with flask_app.app_context():
            style = child_settings(record_id).get("menu_style", "keypad")
        await q.message.reply_text(
            "🔤 FONT / MENU STYLE\n\nKindly choose your font.\nWhich style would you like your main menu to look like?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(("✅ " if style == "inline" else "") + "Inline", callback_data="user:admin_font:inline"),
                 InlineKeyboardButton(("✅ " if style == "keypad" else "") + "Keypad", callback_data="user:admin_font:keypad")],
                [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
            ])
        )
        return

    if data in ("user:admin_font:inline", "user:admin_font:keypad"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only the bot owner can change the menu style.", show_alert=True)
            return
        style = data.rsplit(":", 1)[1]
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            settings["menu_style"] = style
            config.settings = settings
            db.session.commit()
        with flask_app.app_context():
            menu_owner = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            old_menu_id = (menu_owner.menu_message_id if menu_owner and menu_owner.menu_message_id
                           else context.user_data.get("child_main_menu_message_id"))
            old_menu_chat_id = (menu_owner.menu_chat_id if menu_owner and menu_owner.menu_chat_id
                               else context.user_data.get("child_main_menu_chat_id") or q.message.chat_id)
        # The selected style is saved now. The user will see the new layout
        # the next time they send /start.
        await context.bot.send_message(
            chat_id=q.message.chat_id,
            text="✅ Updated successfully. Kindly send /start to view the new update."
        )
        context.user_data.pop("child_state", None)

        # Remove the old dashboard and style chooser; /start will create
        # and save the new dashboard in the selected style.
        for obsolete_id, obsolete_chat_id in (
            (old_menu_id, old_menu_chat_id),
            (q.message.message_id if q.message else None, q.message.chat_id if q.message else None),
        ):
            if obsolete_id and obsolete_chat_id:
                try:
                    await context.bot.delete_message(
                        chat_id=int(obsolete_chat_id),
                        message_id=int(obsolete_id)
                    )
                except Exception as exc:
                    log.debug("Could not remove previous menu/chooser message: %s", str(exc)[:160])
        return

    if data.startswith("user:menu:"):
        with flask_app.app_context():
            current_style = child_settings(record_id).get("menu_style", "keypad")
        if current_style != "inline":
            await q.answer("Inline menu is disabled. Use the keypad menu instead.", show_alert=True)
            return
        action = data.rsplit(":", 1)[1]
        if action == "refresh":
            account = child_account_summary(record_id, uid, q.from_user)
            name = context.application.bot_data.get("botworld_name", "this bot")
            await q.edit_message_text(
                f"👋 Welcome to {name}!\n\n{account}",
                reply_markup=child_inline_menu_keyboard()
            )
            return
        action_text = {
            "invite": "👥 Invite", "tasks": "📋 Tasks", "bonus": "🎁 Bonus",
            "gift": "🎟 Gift Code", "withdraw": "💸 Withdraw",
            "support": "💬 Support", "statistics": "📊 Statistics"
        }.get(action)
        if not action_text:
            return
        synthetic_message = SimpleNamespace(text=action_text, caption=None, reply_text=q.message.reply_text)
        synthetic_update = SimpleNamespace(effective_user=q.from_user, effective_message=synthetic_message)
        await child_user_text(synthetic_update, context)
        return

    if data == "user:admin_earnings":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.message.reply_text("⛔ Only the bot owner can manage earning settings.")
            return
        context.user_data.pop("child_state", None)
        await show_child_earning_settings(q.message, record_id)
        return

    if data.startswith("user:earning:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only the bot owner can manage earning settings.", show_alert=True)
            return
        parts = data.split(":")
        if data == "user:earning:open":
            context.user_data.pop("child_state", None)
            await show_child_earning_settings(q.message, record_id)
            return
        if len(parts) == 4 and parts[2:] == ["currency", "set"]:
            context.user_data["child_state"] = "earning_currency"
            await q.message.reply_text("Kindly enter bot currency.")
            return
        if len(parts) == 4 and parts[2] == "set" and parts[3] in EARNING_SETTING_KEYS:
            key = parts[3]
            context.user_data["child_state"] = "earning_set:" + key
            amount_labels = {
                "referral_reward": "referral reward",
                "minimum_withdrawal": "minimum withdrawal",
                "maximum_withdrawal": "maximum withdrawal",
                "bonus_amount": "daily bonus",
                "welcome_bonus": "welcome bonus for each new user",
                "withdrawal_fee": "fixed withdrawal fee",
            }
            if key == "withdrawal_percentage":
                prompt = "Enter the withdrawal percentage (0–100).\n\nSend numbers only. Enter 0 to disable."
            else:
                prompt = (
                    f"Enter the {amount_labels[key]} amount in {CHILD_CURRENCY_NAME.get()}.\n\n"
                    "Send numbers only (decimals are allowed). Enter 0 to disable."
                )
            await q.message.reply_text(prompt)
            return
        if len(parts) == 4 and parts[2] == "remove" and parts[3] in ("bonus_amount", "welcome_bonus", "withdrawal_fee", "withdrawal_percentage"):
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                values = dict(config.settings or {})
                values[parts[3]] = 0
                config.settings = values
                db.session.commit()
            await q.message.reply_text("✅ Setting removed.")
            await show_child_earning_settings(q.message, record_id)
            return
        if data == "user:earning:gift:create":
            context.user_data["child_state"] = "earning_gift_code"
            await q.message.reply_text("🎟 CREATE GIFT CODE\n\nEnter a unique code (4–32 letters or numbers).")
            return
        if len(parts) == 5 and parts[2:4] == ["gift", "list"] and parts[4].isdigit():
            await show_child_gift_codes(q.message, record_id, int(parts[4]))
            return
        if len(parts) == 5 and parts[2:4] == ["gift", "delete"] and parts[4].isdigit():
            with flask_app.app_context():
                gift = GiftCode.query.filter_by(id=int(parts[4]), bot_id=record_id).first()
                if gift:
                    GiftCodeRedemption.query.filter_by(gift_code_id=gift.id, bot_id=record_id).delete(synchronize_session=False)
                    db.session.delete(gift)
                    db.session.commit()
                    removed = True
                else: removed = False
            await q.message.reply_text("✅ Gift code deleted." if removed else "This gift code was not found in this bot.")
            await show_child_gift_codes(q.message, record_id, 0)
            return
        return

    if data == "user:admin_withdrawal":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage withdrawal settings.", show_alert=True)
            return
        context.user_data.pop("child_state", None)
        await show_withdrawal_settings(q.message, context)
        return

    if data.startswith("user:wd:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage withdrawal settings.", show_alert=True)
            return
        parts=data.split(":")
        action=parts[2] if len(parts)>2 else ""
        option=parts[3] if len(parts)>3 else ""
        with flask_app.app_context():
            owner=User.query.filter_by(telegram_id=uid).first()
            premium=bool(owner and owner.is_premium)
            settings=child_settings(record_id)
        if action == "enable" and option in ("on", "off"):
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                values = dict(config.settings or {})
                values["withdrawal_enabled"] = option == "on"
                config.settings = values
                db.session.commit()
            await q.message.reply_text("✅ Withdrawals turned " + option.upper() + ".")
            await show_withdrawal_settings(q.message, context)
            return
        if action=="photo" and option=="set":
            if premium:
                await q.message.reply_text("Which withdrawal photo would you like to set?",reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Pending Withdrawal Photo",callback_data="user:wd:photo:pending")],
                    [InlineKeyboardButton("Paid Withdrawal Photo",callback_data="user:wd:photo:paid")],
                    [InlineKeyboardButton("Rejected Withdrawal Photo",callback_data="user:wd:photo:rejected")]]))
            else:
                context.user_data["child_state"]="withdrawal_photo_pending"
                await q.message.reply_text("Send the withdrawal photo.")
            return
        if action=="photo" and option=="remove":
            if premium:
                await q.message.reply_text("Which withdrawal photo would you like to remove?",reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Pending Photo",callback_data="user:wd:photo:remove_pending")],
                    [InlineKeyboardButton("Paid Photo",callback_data="user:wd:photo:remove_paid")],
                    [InlineKeyboardButton("Rejected Photo",callback_data="user:wd:photo:remove_rejected")]]))
            else:
                with flask_app.app_context():
                    config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                    values=dict(config.settings or {}) if config else {}
                    values.pop("withdrawal_photo_pending",None)
                    if config: config.settings=values; db.session.commit()
                await q.message.reply_text("✅ Pending withdrawal photo removed.")
                await show_withdrawal_settings(q.message,context)
            return
        if action=="photo" and option in ("pending","paid","rejected"):
            if option!="pending" and not premium:
                await q.answer("Paid and Rejected photos are Premium features.",show_alert=True); return
            context.user_data["child_state"]="withdrawal_photo_"+option
            await q.message.reply_text("Send the "+option.title()+" withdrawal photo.")
            return
        if action=="photo" and option.startswith("remove_"):
            status=option[7:]
            if status not in ("pending","paid","rejected") or (status!="pending" and not premium): return
            with flask_app.app_context():
                config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                values=dict(config.settings or {}) if config else {}
                values.pop("withdrawal_photo_"+status,None)
                if config: config.settings=values; db.session.commit()
            await q.message.reply_text("✅ "+status.title()+" withdrawal photo removed.")
            await show_withdrawal_settings(q.message,context); return
        if action=="format":
            rows = [
                [InlineKeyboardButton("🟡 Set Pending Format",callback_data="user:wd:status:pending"),
                 InlineKeyboardButton("🗑 Remove Pending Format",callback_data="user:wd:formatremove:pending")]
            ]
            if premium:
                rows.extend([
                    [InlineKeyboardButton("🟢 Set Paid Format",callback_data="user:wd:status:paid"),
                     InlineKeyboardButton("🗑 Remove Paid Format",callback_data="user:wd:formatremove:paid")],
                    [InlineKeyboardButton("🔴 Set Rejected Format",callback_data="user:wd:status:rejected"),
                     InlineKeyboardButton("🗑 Remove Rejected Format",callback_data="user:wd:formatremove:rejected")]
                ])
            rows.append([InlineKeyboardButton("⬅️ Withdrawal Settings",callback_data="user:admin_withdrawal")])
            await q.message.reply_text(
                "📝 WITHDRAWAL FORMAT SETTINGS\n\n"
                "Choose the status format you want to configure.\n\n"
                + ("💎 Premium: Pending, Paid and Rejected formats are available."
                   if premium else "Free plan: only the Pending format is available."),
                reply_markup=InlineKeyboardMarkup(rows))
            return
        if action=="formatremove" and option in ("pending","paid","rejected"):
            if option != "pending" and not premium:
                await q.answer("Paid and Rejected formats are Premium features.",show_alert=True)
                return
            with flask_app.app_context():
                config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                values=dict(config.settings or {}) if config else {}
                values.pop("withdrawal_format_"+option,None)
                if config:
                    config.settings=values
                    db.session.commit()
            await q.message.reply_text("✅ "+option.title()+" withdrawal format reset to its default.")
            await show_withdrawal_settings(q.message,context)
            return
        if action=="status" and option in ("pending","paid","rejected"):
            if option!="pending" and not premium:
                await q.answer("Paid and Rejected formats are Premium features.",show_alert=True); return
            await q.message.reply_text(option.title()+" Withdrawal Format\n\n"+withdrawal_format_text(option,0,context)+"\n\nFormat 1 of 3",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("CHOOSE",callback_data=f"user:wd:choose:{option}:0")],
                    [InlineKeyboardButton("NEXT",callback_data=f"user:wd:page:{option}:1")]])); return
        if action=="page" and len(parts)==5 and parts[3] in ("pending","paid","rejected") and parts[4].isdigit():
            status,page=parts[3],int(parts[4])
            if status!="pending" and not premium: return
            page=max(0,min(2,page))
            rows=[[InlineKeyboardButton("CHOOSE",callback_data=f"user:wd:choose:{status}:{page}")]]
            nav=[]
            if page: nav.append(InlineKeyboardButton("PREVIOUS",callback_data=f"user:wd:page:{status}:{page-1}"))
            if page<2: nav.append(InlineKeyboardButton("NEXT",callback_data=f"user:wd:page:{status}:{page+1}"))
            if nav: rows.append(nav)
            await q.message.edit_text(status.title()+" Withdrawal Format\n\n"+withdrawal_format_text(status,page,context)+f"\n\nFormat {page+1} of 3",reply_markup=InlineKeyboardMarkup(rows)); return
        if action=="choose" and len(parts)==5 and parts[3] in ("pending","paid","rejected") and parts[4].isdigit():
            status,page=parts[3],int(parts[4])
            if status!="pending" and not premium: return
            if not 0<=page<=2: return
            with flask_app.app_context():
                config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config: config=BotConfiguration(bot_id=record_id,settings={}); db.session.add(config)
                values=dict(config.settings or {}); values["withdrawal_format_"+status]=page
                config.settings=values; db.session.commit()
            if premium and status=="pending":
                await q.message.edit_text("✅ Pending Withdrawal Format "+str(page+1)+" selected.\n\nNow choose your Paid Withdrawal Format.")
                await q.message.reply_text("Paid Withdrawal Format\n\n"+withdrawal_format_text("paid",0,context)+"\n\nFormat 1 of 3",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("CHOOSE",callback_data="user:wd:choose:paid:0")],
                        [InlineKeyboardButton("NEXT",callback_data="user:wd:page:paid:1")]])); return
            if premium and status=="paid":
                await q.message.edit_text("✅ Paid Withdrawal Format "+str(page+1)+" selected.\n\nNow choose your Rejected Withdrawal Format.")
                await q.message.reply_text("Rejected Withdrawal Format\n\n"+withdrawal_format_text("rejected",0,context)+"\n\nFormat 1 of 3",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("CHOOSE",callback_data="user:wd:choose:rejected:0")],
                        [InlineKeyboardButton("NEXT",callback_data="user:wd:page:rejected:1")]])); return
            await q.message.edit_text("✅ "+status.title()+" Withdrawal Format "+str(page+1)+" selected.")
            await show_withdrawal_settings(q.message,context); return
        if action=="approval" and option in ("on","off"):
            if not premium:
                await q.answer("Auto Approval is a Premium feature.",show_alert=True); return
            with flask_app.app_context():
                config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config: config=BotConfiguration(bot_id=record_id,settings={}); db.session.add(config)
                values=dict(config.settings or {})
                payment_channel=values.get("payment_channel")
                has_payment_channel=isinstance(payment_channel,dict) and bool(payment_channel.get("chat_id"))
                if option=="off" and not has_payment_channel:
                    await q.answer("Add a Payment Channel before turning Auto Approve OFF.",show_alert=True)
                    return
                values["auto_approve_withdrawals"]=option=="on"
                values.pop("approve_withdrawals",None)
                config.settings=values
                db.session.commit()
            await q.message.reply_text("✅ Auto Approval turned "+("ON" if option=="on" else "OFF")+".")
            await show_withdrawal_settings(q.message,context); return
        if action=="limitremove":
            with flask_app.app_context():
                config=BotConfiguration.query.filter_by(bot_id=record_id).first()
                values=dict(config.settings or {}) if config and isinstance(config.settings,dict) else {}
                removed=any(k in values for k in ("daily_withdrawal_amount_limit","daily_withdrawal_count_limit"))
                values.pop("daily_withdrawal_amount_limit",None)
                values.pop("daily_withdrawal_count_limit",None)
                if config:
                    config.settings=values
                    db.session.commit()
            context.user_data.pop("child_state",None)
            await q.message.reply_text("✅ Withdrawal Limit removed. There is no daily withdrawal limit now." if removed else "No Withdrawal Limit is set.")
            await show_withdrawal_settings(q.message,context)
            return
        if action=="limits":
            await q.message.reply_text("What would you like to set?",reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Daily Withdrawal Amount Limit",callback_data="user:wd:limit:amount")],
                [InlineKeyboardButton("Daily Withdrawal Count Limit",callback_data="user:wd:limit:count")],
                [InlineKeyboardButton("⬅️ Withdrawal Settings",callback_data="user:admin_withdrawal")]])); return
        if action=="limit" and option in ("amount","count"):
            with flask_app.app_context():
                current=child_settings(record_id)
                other_key="daily_withdrawal_count_limit" if option=="amount" else "daily_withdrawal_amount_limit"
                other_is_set=bool(current.get(other_key))
            if other_is_set:
                current_label="daily withdrawal count limit" if option=="amount" else "daily withdrawal amount limit"
                new_label="daily withdrawal amount limit" if option=="amount" else "daily withdrawal count limit"
                await q.message.reply_text(
                    f"You have already set the {current_label}. Would you like to change it to the {new_label}?",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("Yes",callback_data="user:wd:limitconfirm:"+option),
                        InlineKeyboardButton("No",callback_data="user:wd:limitcancel")
                    ]])
                )
                return
            context.user_data["child_state"]="withdrawal_daily_limit_"+option
            await q.message.reply_text("Enter the daily withdrawal "+("amount" if option=="amount" else "count")+" limit. Enter 0 to disable the limit."); return
        if action=="limitconfirm" and option in ("amount","count"):
            context.user_data["child_state"]="withdrawal_daily_limit_"+option
            await q.message.reply_text("Enter the daily withdrawal "+("amount" if option=="amount" else "count")+" limit. Enter 0 to disable the limit."); return
        if action=="limitcancel":
            context.user_data.pop("child_state",None)
            await q.message.reply_text("Your existing daily withdrawal limit has been kept.")
            await show_withdrawal_settings(q.message,context); return
        return

    if data.startswith("user:withdrawreview:"):
        if uid != child_admin_id(context):
            return
        with flask_app.app_context():
            owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
            owner_is_premium = bool(owner and owner.is_premium)
        if not owner_is_premium:
            await q.answer("Withdrawal approval is a Premium feature.", show_alert=True)
            return
        parts = data.split(":")
        if len(parts) != 4 or not parts[2].isdigit() or parts[3] not in ("approve", "decline"):
            return
        wid, decision = int(parts[2]), parts[3]
        with flask_app.app_context():
            row = db.session.get(BotWithdrawal, wid)
            if not row or row.bot_id != record_id or row.status != "pending":
                row = None
            if row:
                user = db.session.get(BotUser, row.bot_user_id)
                target_id = int(user.telegram_id) if user else None
                channel = child_settings(record_id).get("payment_channel")
                owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
                owner_is_premium = bool(owner and owner.is_premium)
        if not row:
            await q.edit_message_text((q.message.text or "") + "\n\nSTATUS: ALREADY HANDLED", reply_markup=None)
            return
        if decision == "decline":
            context.user_data["child_state"] = "withdrawal_decline_reason"
            context.user_data["withdrawal_decline_id"] = wid
            context.user_data["withdrawal_admin_message_id"] = q.message.message_id
            context.user_data["withdrawal_admin_chat_id"] = q.message.chat_id
            context.user_data["withdrawal_admin_message_text"] = q.message.text or "WITHDRAWAL APPROVAL REQUEST"
            await q.edit_message_text(
                (q.message.text or "WITHDRAWAL APPROVAL REQUEST") + "\n\n⏳ STATUS: WAITING FOR DECLINE REASON",
                reply_markup=None
            )
            await context.bot.send_message(chat_id=uid, text=f"Enter the reason for declining withdrawal WD-{wid}.")
            return

        with flask_app.app_context():
            row = db.session.get(BotWithdrawal, wid)
            if not row or row.bot_id != record_id or row.status != "pending":
                row = None
            else:
                row.status = "paid"
                db.session.commit()
                user = db.session.get(BotUser, row.bot_user_id)
                target_id = int(user.telegram_id) if user else None
                channel = child_settings(record_id).get("payment_channel")
        if not row:
            await q.edit_message_text((q.message.text or "") + "\n\nSTATUS: ALREADY HANDLED", reply_markup=None)
            return
        original_admin_text = q.message.text or "WITHDRAWAL APPROVAL REQUEST"
        await q.edit_message_text(original_admin_text + "\n\n✅ STATUS: APPROVED", reply_markup=None)
        if isinstance(channel, dict) and channel.get("chat_id"):
            try:
                await send_withdrawal_status(context.bot, int(channel["chat_id"]), "paid", row, user, context)
            except Exception as exc:
                log.exception("Could not send paid receipt to payment channel for withdrawal %s", wid)
                try:
                    await context.bot.send_message(
                        chat_id=child_admin_id(context),
                        text=f"⚠️ Withdrawal WD-{wid} was approved, but its paid receipt could not be sent to the configured Payment Channel. Telegram error: {str(exc)[:700]}\n\nCheck that this bot is still an administrator in the channel and can post messages."
                    )
                except Exception:
                    log.exception("Could not notify owner about failed payment-channel delivery for withdrawal %s", wid)
        if target_id:
            try:
                if isinstance(channel, dict) and channel.get("chat_id"):
                    await context.bot.send_message(chat_id=target_id, text="✅ Your withdrawal has been approved. Kindly check your wallet.")
                else:
                    await context.bot.send_message(chat_id=target_id, text="✅ Your withdrawal has been approved.")
            except Exception as exc:
                log.warning("Could not notify user %s about approved withdrawal %s: %s",
                            target_id, wid, str(exc)[:180])
        return

    if data == "user:admin_balance":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage balances.", show_alert=True)
            return
        context.user_data.pop("child_state", None)
        await show_child_balance_settings(q.message)
        return

    if data.startswith("user:balance:") and len(data.split(":")) == 3:
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage balances.", show_alert=True)
            return
        parts = data.split(":")
        action = parts[2] if len(parts) > 2 else ""
        if action in ("add", "deduct"):
            context.user_data["child_state"] = f"balance_{action}_user"
            context.user_data.pop("balance_target_user_id", None)
            await q.message.reply_text("Enter the Telegram user ID.")
            return
        if action == "check":
            context.user_data["child_state"] = "balance_check_user"
            await q.message.reply_text("Enter the user's Telegram ID.")
            return
        if action == "total":
            from decimal import Decimal
            with flask_app.app_context():
                total = db.session.query(db.func.coalesce(db.func.sum(BotUser.balance), 0)).filter(BotUser.bot_id == record_id).scalar()
                users_count = BotUser.query.filter_by(bot_id=record_id).count()
            await q.message.reply_text(
                f"🌐 BOT TOTAL BALANCE\n\nTotal balance of all users: {child_money(total or Decimal('0'))}\nRegistered users: {users_count}",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Balance Settings", callback_data="user:admin_balance")]])
            )
            return
        if action == "clear":
            await q.message.reply_text(
                "⚠️ CLEAR ALL BALANCE HISTORY?\n\nThis will set every user's balance in this bot to zero and permanently delete all withdrawal records, including pending and completed withdrawals. User accounts and referral relationships will remain.\n\nYou must confirm twice before this happens.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("Continue to First Confirmation", callback_data="user:balance:clear:step1")],
                    [InlineKeyboardButton("Cancel", callback_data="user:admin_balance")]
                ])
            )
            return
        return

    if data == "user:balance:clear:step1":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        await q.message.reply_text(
            "⚠️ FIRST CONFIRMATION\n\nEvery user's balance will be set to zero, and all withdrawal records for this bot will be deleted. This cannot be undone. Continue?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Yes, Continue", callback_data="user:balance:clear:step2")],
                [InlineKeyboardButton("Cancel", callback_data="user:admin_balance")]
            ])
        )
        return

    if data == "user:balance:clear:step2":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        from decimal import Decimal
        with flask_app.app_context():
            users = BotUser.query.filter_by(bot_id=record_id).all()
            for bot_user in users:
                bot_user.balance = Decimal("0.00")
            deleted_withdrawals = BotWithdrawal.query.filter_by(bot_id=record_id).delete(synchronize_session=False)
            db.session.commit()
        await q.message.reply_text(
            "✅ BALANCE HISTORY CLEARED\n\n"
            f"User balances reset: {len(users)}\n"
            f"Withdrawal records deleted: {deleted_withdrawals}\n"
            "User accounts and referral relationships were preserved.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Balance Settings", callback_data="user:admin_balance")]])
        )
        return

    if data == "user:admin_tasks":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage tasks.", show_alert=True)
            return
        context.user_data.pop("child_state", None)
        await show_child_task_settings(q.message, context)
        return

    if data.startswith("user:taskadmin:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only this bot's owner can manage tasks.", show_alert=True)
            return
        parts = data.split(":")
        action = parts[2] if len(parts) > 2 else ""
        kind = parts[3] if len(parts) > 3 else ""
        if action == "add" and kind in ("normal", "auto"):
            if kind == "auto":
                with flask_app.app_context():
                    owner = User.query.filter_by(telegram_id=uid).first()
                    if not owner or not owner.is_premium:
                        await q.answer("Auto-approve Telegram tasks are for Premium owners only.", show_alert=True)
                        return
            context.user_data["pending_task"] = {"kind": kind}
            context.user_data["child_state"] = f"task_add_{kind}_title"
            await q.message.reply_text("Enter the task title.")
            return
        if action == "remove" and kind in ("normal", "auto"):
            if kind == "auto":
                with flask_app.app_context():
                    owner = User.query.filter_by(telegram_id=uid).first()
                    if not owner or not owner.is_premium:
                        await q.answer("Auto-approve Telegram tasks are for Premium owners only.", show_alert=True)
                        return
            with flask_app.app_context():
                tasks = list(child_settings(record_id).get("tasks" if kind == "normal" else "auto_approve_tasks", []) or [])
            if not tasks:
                await q.message.reply_text("No tasks are available to remove.")
                return
            rows = [[InlineKeyboardButton("🗑 " + str(t.get("title", "Task"))[:48],
                     callback_data=f"user:taskadmin:delete:{kind}:{t.get('key','')}")] for t in tasks[:40]]
            rows.append([InlineKeyboardButton("⬅️ Task Settings", callback_data="user:admin_tasks")])
            await q.message.reply_text("Select a task to remove:", reply_markup=InlineKeyboardMarkup(rows))
            return
        if action == "delete" and kind in ("normal", "auto") and len(parts) == 5:
            key = parts[4]
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                settings = dict(config.settings or {}) if config else {}
                field = "tasks" if kind == "normal" else "auto_approve_tasks"
                before = list(settings.get(field, []) or [])
                settings[field] = [t for t in before if str(t.get("key")) != key]
                removed = len(before) != len(settings[field])
                if config:
                    config.settings = settings
                    db.session.commit()
            await q.message.reply_text("✅ Task removed." if removed else "Task not found.")
            await show_child_task_settings(q.message, context)
            return
        if action == "stats":
            with flask_app.app_context():
                tasks = child_all_tasks(child_settings(record_id))
                counts = {str(t.get("key")): BotTaskCompletion.query.filter_by(
                    bot_id=record_id, task_key=str(t.get("key")), status="approved").count() for t in tasks}
            if not tasks:
                await q.message.reply_text("📊 TASK STATISTICS\n\nNo tasks have been added.")
            else:
                lines = ["📊 TASK STATISTICS", ""]
                lines.extend(f"{t.get('title', 'Task')} = {counts.get(str(t.get('key')), 0)}" for t in tasks)
                await q.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⬅️ Task Settings", callback_data="user:admin_tasks")]]))
            return
        if action == "withdraw" and not kind:
            with flask_app.app_context():
                enabled = bool(child_settings(record_id).get("task_before_withdrawal_enabled"))
            if enabled:
                await q.message.reply_text("Task Before Withdrawal is ON.", reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔴 Disable", callback_data="user:taskadmin:withdraw:off")],
                    [InlineKeyboardButton("⬅️ Task Settings", callback_data="user:admin_tasks")]]))
            else:
                await q.message.reply_text("Task Before Withdrawal is OFF.", reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🟢 Enable", callback_data="user:taskadmin:withdraw:on")],
                    [InlineKeyboardButton("⬅️ Task Settings", callback_data="user:admin_tasks")]]))
            return
        if action == "withdraw" and kind == "on":
            context.user_data["child_state"] = "task_withdrawal_count"
            await q.message.reply_text("Enter the number of approved tasks required before withdrawal. Enter a number from 1 up to the number of available tasks.")
            return
        if action == "withdraw" and kind == "off":
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if config:
                    settings = dict(config.settings or {})
                    settings["task_before_withdrawal_enabled"] = False
                    config.settings = settings
                    db.session.commit()
            await q.message.reply_text("✅ Task Before Withdrawal disabled.")
            await show_child_task_settings(q.message, context)
            return

    if data.startswith("user:taskreview:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.answer("Only the bot owner can approve tasks.", show_alert=True)
            return
        parts = data.split(":")
        if len(parts) != 4 or not parts[2].isdigit() or parts[3] not in ("approve", "reject"):
            return
        completion_id, decision = int(parts[2]), parts[3]
        with flask_app.app_context():
            completion = db.session.get(BotTaskCompletion, completion_id)
            if not completion or completion.bot_id != record_id or completion.status != "pending":
                completion = None
            if completion:
                target_id, reward = int(completion.telegram_id), float(completion.reward or 0)
        if not completion:
            await q.message.reply_text("This request was already handled.")
            return
        if decision == "reject":
            context.user_data["child_state"] = "task_decline_reason"
            context.user_data["task_decline_completion_id"] = completion_id
            context.user_data["task_decline_admin_chat_id"] = q.message.chat_id
            context.user_data["task_decline_admin_message_id"] = q.message.message_id
            context.user_data["task_decline_admin_caption"] = q.message.caption or "TASK APPROVAL REQUEST"
            await q.message.reply_text("Enter a reason for declining this task.")
            return
        with flask_app.app_context():
            completion = db.session.get(BotTaskCompletion, completion_id)
            if not completion or completion.bot_id != record_id or completion.status != "pending":
                completion = None
            if completion:
                completion.status = "approved"
                user = db.session.get(BotUser, completion.bot_user_id)
                if user:
                    user.balance = float(user.balance or 0) + float(completion.reward or 0)
                completion.approved_at = utcnow()
                target_id, reward = int(completion.telegram_id), float(completion.reward or 0)
                db.session.commit()
        if not completion:
            await q.message.reply_text("This request was already handled.")
            return
        try:
            await context.bot.send_message(target_id, "✅ Task approved. Reward added: " + child_money(reward))
        except Exception:
            log.exception("Could not notify task submitter")
        try:
            await q.edit_message_caption(caption=(q.message.caption or "TASK APPROVAL REQUEST") + "\n\n✅ STATUS: APPROVED", reply_markup=None)
        except Exception:
            await q.edit_message_text("Task approved.", reply_markup=None)
        return

    if data.startswith("user:taskopen:"):
        key = data.split(":", 2)[2]
        with flask_app.app_context():
            settings = child_settings(record_id)
            task = next((t for t in child_all_tasks(settings) if str(t.get("key")) == key), None)
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            completion = BotTaskCompletion.query.filter_by(bot_id=record_id, task_key=key, telegram_id=uid).first()
        if not task or not user:
            await q.message.reply_text("This task is no longer available.")
            return
        status = completion.status if completion else "not_started"
        rows = []
        link = str(task.get("link", ""))
        if link.startswith(("https://", "http://")):
            rows.append([InlineKeyboardButton("Open Task", url=link)])
        if status == "approved":
            rows.append([InlineKeyboardButton("✅ Approved", callback_data="user:taskstatus")])
        elif status == "pending":
            rows.append([InlineKeyboardButton("⏳ Awaiting Approval", callback_data="user:taskstatus")])
        else:
            rows.append([InlineKeyboardButton("🎯 Claim Task" if task.get("kind") == "auto" else "📨 Submit for Approval",
                                               callback_data=f"user:taskdone:{key}")])
        await q.message.reply_text(
            f"📋 {task.get('title', 'Task')}\n\n{str(task.get('description', ''))[:2500]}\n\nReward: {child_money(task.get('reward', 0))}",
            reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("user:taskdone:"):
        key = data.split(":", 2)[2]
        with flask_app.app_context():
            settings = child_settings(record_id)
            task = next((t for t in child_all_tasks(settings) if str(t.get("key")) == key), None)
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            completion = BotTaskCompletion.query.filter_by(bot_id=record_id, task_key=key, telegram_id=uid).first()
        if not task or not user:
            await q.message.reply_text("This task is no longer available.")
            return
        if completion and completion.status == "approved":
            await q.answer("This task is already approved.", show_alert=True)
            return
        if task.get("kind") == "auto":
            try:
                member = await context.bot.get_chat_member(chat_id=int(task.get("chat_id")), user_id=uid)
                member_ok = member.status in ("member", "administrator", "creator") or (member.status == "restricted" and bool(getattr(member, "is_member", False)))
            except Exception:
                member_ok = False
            if not member_ok:
                await q.message.reply_text("Membership not detected. Join the channel, then tap I've Joined.")
                return
            with flask_app.app_context():
                completion = BotTaskCompletion.query.filter_by(bot_id=record_id, task_key=key, telegram_id=uid).first()
                if not completion:
                    completion = BotTaskCompletion(bot_id=record_id, task_key=key, bot_user_id=user.id, telegram_id=uid, status="approved", reward=task.get("reward", 0), approved_at=utcnow())
                    db.session.add(completion)
                    user.balance = float(user.balance or 0) + float(task.get("reward", 0) or 0)
                elif completion.status != "approved":
                    completion.status = "approved"
                    completion.reward = task.get("reward", 0)
                    completion.approved_at = utcnow()
                    user.balance = float(user.balance or 0) + float(task.get("reward", 0) or 0)
                db.session.commit()
            await q.message.reply_text("✅ Task completed successfully. Your reward has been added to your balance instantly: " + child_money(task.get("reward", 0)))
            return
        if completion and completion.status == "pending":
            await q.answer("Your task is already awaiting approval.", show_alert=True)
            return
        context.user_data["child_state"] = "task_submit_photo"
        context.user_data["task_submit_key"] = key
        await q.message.reply_text("📸 Send a photo or screenshot as proof that you completed this task. Your submission will be sent to the admin for approval.")
        return

    if data == "user:taskstatus":
        await q.answer("Your task status is shown on its task details.", show_alert=True)
        return

    if data == "user:admin_channels":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.message.reply_text("⛔ Only the bot owner can manage channel settings.")
            return
        context.user_data.pop("child_state", None)
        await show_child_channel_settings(q.message, context)
        return

    if data == "user:channel_security":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        with flask_app.app_context():
            owner = User.query.filter_by(telegram_id=uid).first()
            if not owner or not owner.is_premium:
                await q.answer("Channel Security is available to Premium owners only.", show_alert=True)
                return
            enabled = bool(child_settings(record_id).get("channel_security_enabled"))
        description = (
            "🔐 CHANNEL SECURITY\n\n"
            "When an invited user leaves even ONE monitored channel "
            "(Developer, Force Join, or Payment), their inviter's referral reward "
            "is deducted once. The user must rejoin every required channel and tap "
            "I've Joined before menu access is restored. Normal Channels are excluded.\n\n"
            f"Status: {'ON' if enabled else 'OFF'}"
        )
        await q.message.reply_text(description, reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🟢 Turn On", callback_data="user:channel_security:on"),
             InlineKeyboardButton("🔴 Turn Off", callback_data="user:channel_security:off")],
            [InlineKeyboardButton("⬅️ Channel Settings", callback_data="user:admin_channels")]
        ]))
        return

    if data in ("user:channel_security:on", "user:channel_security:off"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        with flask_app.app_context():
            owner = User.query.filter_by(telegram_id=uid).first()
            if not owner or not owner.is_premium:
                await q.answer("Channel Security is available to Premium owners only.", show_alert=True)
                return
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            settings["channel_security_enabled"] = data.endswith(":on")
            config.settings = settings
            if settings["channel_security_enabled"]:
                try:
                    reward_amount = max(0.0, float(settings.get("referral_reward", 0) or 0))
                except (TypeError, ValueError):
                    reward_amount = 0.0
                invitees = BotUser.query.filter(
                    BotUser.bot_id == record_id, BotUser.referred_by.isnot(None)
                ).all()
                for invitee in invitees:
                    existing_record = ReferralSecurityRecord.query.filter_by(
                        bot_id=record_id, invitee_id=invitee.id
                    ).first()
                    if not existing_record:
                        db.session.add(ReferralSecurityRecord(
                            bot_id=record_id, invitee_id=invitee.id,
                            inviter_id=invitee.referred_by, reward_amount=reward_amount
                        ))
            db.session.commit()
            enabled = settings["channel_security_enabled"]
        await q.message.reply_text(
            "✅ Channel Security turned " + ("ON." if enabled else "OFF."),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔐 Channel Security", callback_data="user:channel_security"),
                InlineKeyboardButton("⬅️ Channel Settings", callback_data="user:admin_channels")
            ]])
        )
        return

    if data.startswith("user:channel_add:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        kind = data.rsplit(":", 1)[1]
        prompts = {
            "force": ("channel_add_force_title", "➕ ADD FORCE JOIN CHANNEL\n\nEnter the channel title."),
            "normal": ("channel_add_normal_title", "➕ ADD NORMAL CHANNEL\n\nEnter the channel title."),
            "payment": ("channel_add_payment_link", "💳 ADD PAYMENT CHANNEL\n\nEnter the public Telegram channel link. The bot must be an administrator."),
            "whatsapp": ("channel_add_whatsapp_link", "📱 ADD WHATSAPP CHANNEL\n\nEnter the WhatsApp channel link."),
            "whatsapp_count": ("channel_add_whatsapp_count", "🔢 Enter how many times the WhatsApp channel should appear (1–20)."),
        }
        if kind not in prompts:
            return
        state, prompt = prompts[kind]
        context.user_data["child_state"] = state
        await q.message.reply_text(prompt)
        return

    if data.startswith("user:channel_list:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        kind = data.rsplit(":", 1)[1]
        with flask_app.app_context():
            settings = child_settings(record_id)
            entries = settings.get("force_join_channels" if kind == "force" else "normal_channels" if kind == "normal" else "whatsapp_channels", []) or []
        if not entries:
            await q.message.reply_text("No channels have been added in this section.")
            return
        rows = []
        for index, channel in enumerate(entries):
            title = str(channel.get("title", channel.get("link", "Channel")))[:45]
            rows.append([InlineKeyboardButton("🗑 " + title, callback_data=f"user:channel_remove:{kind}:{index}")])
        rows.append([InlineKeyboardButton("⬅️ Channel Settings", callback_data="user:admin_channels")])
        await q.message.reply_text("Select a channel to remove:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "user:channel_remove:developer":
        if not child_admin_allowed(context, uid, "channel_settings"):
            return
        with flask_app.app_context():
            owner = User.query.filter_by(telegram_id=uid).first()
            if not owner or not owner.is_premium:
                await q.answer("Remove Developer Channel is available to Premium owners only.", show_alert=True)
                return
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            settings["developer_channel_enabled"] = False
            config.settings = settings
            db.session.commit()
        await q.answer("Developer Channel removed from this bot's join requirements.")
        await show_child_channel_settings(q.message, context)
        return

    if data.startswith("user:channel_remove:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            return
        parts = data.split(":")
        if len(parts) == 4 and parts[2] in ("force", "normal", "whatsapp") and parts[3].isdigit():
            kind, index = parts[2], int(parts[3])
            key = {"force": "force_join_channels", "normal": "normal_channels", "whatsapp": "whatsapp_channels"}[kind]
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                settings = dict(config.settings or {}) if config and isinstance(config.settings, dict) else {}
                entries = list(settings.get(key, []) or [])
                if 0 <= index < len(entries):
                    removed = entries.pop(index)
                    settings[key] = entries
                    if kind == "whatsapp":
                        settings.pop("whatsapp_appearance_count", None)
                    config.settings = settings
                    db.session.commit()
                    did_remove = True
                else:
                    did_remove = False
            await q.message.reply_text("✅ Channel removed." if did_remove else "This channel is no longer in the list.")
            await show_child_channel_settings(q.message, context)
            return
        if len(parts) == 3 and parts[2] == "payment":
            with flask_app.app_context():
                owner = User.query.filter_by(telegram_id=uid).first()
                if not owner or not owner.is_premium:
                    await q.answer("Premium owners only.", show_alert=True)
                    return
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                settings = dict(config.settings or {}) if config and isinstance(config.settings, dict) else {}
                if not settings.get("payment_channel"):
                    removed = False
                else:
                    settings.pop("payment_channel", None)
                    config.settings = settings
                    db.session.commit()
                    removed = True
            await q.message.reply_text("✅ Payment channel removed." if removed else "No payment channel is set.")
            await show_child_channel_settings(q.message, context)
            return
    if data == "user:admin_status" or data.startswith("user:status:"):
        if uid != child_admin_id(context):
            await q.message.reply_text("Status Settings are available to this bot's owner only.")
            return
        if data == "user:status:clear_history:begin":
            await q.message.reply_text(
                "⚠️ CLEAR BOT HISTORY\n\n"
                "This will permanently erase this bot's users, balances, referrals, "
                "withdrawals, gift codes and redemptions, task records, admins, admin "
                "activity, support history, verification sessions, and all custom settings "
                "including channels and menu configuration.\n\n"
                "The bot's Telegram connection, token, owner and BOT WORLD registration "
                "will remain intact. The bot will start fresh, like a newly connected bot.\n\n"
                "Do you want to continue to the final confirmation?",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Continue", callback_data="user:status:clear_history:confirm1"),
                    InlineKeyboardButton("Cancel", callback_data="user:admin_status")
                ]])
            )
            return
        if data == "user:status:clear_history:confirm1":
            await q.message.reply_text(
                "🚨 FINAL CONFIRMATION\n\n"
                "This reset cannot be undone. All bot-specific user data, balances, "
                "financial records, referrals, history and settings listed above will be erased.\n\n"
                "The Telegram bot connection will be preserved.\n\n"
                "Are you absolutely sure you want to permanently clear everything?",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🗑 YES, CLEAR EVERYTHING", callback_data="user:status:clear_history:confirm2"),
                    InlineKeyboardButton("Cancel", callback_data="user:admin_status")
                ]])
            )
            return
        if data == "user:status:clear_history:confirm2":
            try:
                with flask_app.app_context():
                    for model in (MiniAppVerificationSession, GiftCodeRedemption,
                                  ReferralSecurityRecord, BotWithdrawal,
                                  BotTaskCompletion, SupportMessage,
                                  AdminActionLog, BotAdmin):
                        db.session.query(model).filter_by(bot_id=record_id).delete(synchronize_session=False)
                    db.session.query(GiftCode).filter_by(bot_id=record_id).delete(synchronize_session=False)
                    db.session.query(BotUser).filter_by(bot_id=record_id).delete(synchronize_session=False)
                    config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                    if config:
                        config.settings = {}
                    db.session.commit()
                for user_state in context.application.user_data.values():
                    user_state.clear()
                await q.message.reply_text(
                    "✅ Everything has been cleared. Your bot connection is still active and the bot is ready to start fresh."
                )
            except Exception:
                with flask_app.app_context():
                    db.session.rollback()
                log.exception("Clear History failed for created bot %s", record_id)
                await q.message.reply_text("❌ Clear History could not be completed. Please try again.")
                return
            data = "user:admin_status"
        actions = {
            "user:status:start": ("bot_active", True, "▶️ Bot started. Ordinary users can access it again."),
            "user:status:stop": ("bot_active", False, "⏹ Bot stopped. Owner controls remain available."),
            "user:status:verification_on": ("verification_enabled", True, "✅ Account verification turned ON."),
            "user:status:verification_off": ("verification_enabled", False, "❌ Account verification turned OFF."),
            "user:status:allow_unverified": ("allow_unverified_users", True, "✅ Unverified access is now allowed."),
            "user:status:deny_unverified": ("allow_unverified_users", False, "🚫 Unverified access is now disabled."),
        }
        if data in actions:
            key, value, notice = actions[data]
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                values = dict(config.settings or {})
                values[key] = value
                config.settings = values
                db.session.commit()
            await q.message.reply_text(notice)
        elif data != "user:admin_status":
            await q.message.reply_text("That Status Settings action is unavailable.")
            return
        with flask_app.app_context():
            values = child_settings(record_id)
        bot_active = values.get("bot_active", True) is not False
        verification_enabled = values.get("verification_enabled", False) is True
        allow_unverified = values.get("allow_unverified_users", False) is True
        await q.message.reply_text(
            "🛡️ STATUS SETTINGS\n\n"
            f"Bot Status: {'ON' if bot_active else 'OFF'}\n"
            f"Account Verification: {'ON' if verification_enabled else 'OFF'}\n"
            f"Allow Unverified Users: {'YES' if allow_unverified else 'NO'}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🟢 Turn On Bot", callback_data="user:status:start"),
                 InlineKeyboardButton("🔴 Turn Off Bot", callback_data="user:status:stop")],
                [InlineKeyboardButton("✅ Turn On Verification", callback_data="user:status:verification_on"),
                 InlineKeyboardButton("❌ Turn Off Verification", callback_data="user:status:verification_off")],
                [InlineKeyboardButton("👤 Allow Unverified Users", callback_data="user:status:allow_unverified"),
                 InlineKeyboardButton("🚫 Don't Allow Unverified Users", callback_data="user:status:deny_unverified")],
                [InlineKeyboardButton("🗑 Clear History", callback_data="user:status:clear_history:begin")],
                [InlineKeyboardButton("⬅️ Admin Panel", callback_data="user:admin_home")]
            ])
        )
        return

    if data == "user:admin_broadcast":
        if not child_admin_allowed(context, uid, child_admin_permission_for_callback(data)):
            await q.message.reply_text("⛔ Only the bot owner can use the admin panel.")
            return
        context.user_data["child_state"] = "admin_broadcast_message"
        await q.message.reply_text(
            "📢 BROADCAST\n\nSend the message or media you want to broadcast. "
            "It will be copied to all users of this bot."
        )
        return

    if data == "user:invite_stats":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            invited = BotUser.query.filter_by(bot_id=record_id, referred_by=user.id).order_by(BotUser.created_at.desc()).limit(100).all() if user else []
            count = BotUser.query.filter_by(bot_id=record_id, referred_by=user.id).count() if user else 0
            inviter = db.session.get(BotUser, user.referred_by) if user and user.referred_by else None
            if inviter and inviter.bot_id != record_id:
                inviter = None
            entries = [
                f"👤 {person.first_name or 'User'}\n"
                f"Username: @{person.username}" if person.username else
                f"👤 {person.first_name or 'User'}\nUsername: Not set"
                for person in invited
            ]
            entries = [
                entry + f"\nStatus: {'Verified' if person.channel_verified else 'Unverified'}"
                for entry, person in zip(entries, invited)
            ]
            inviter_entry = None
            if inviter:
                inviter_entry = (
                    f"👤 INVITED BY\n\n"
                    f"Name: {inviter.first_name or 'User'}\n"
                    f"Username: @{inviter.username}" if inviter.username else
                    f"👤 INVITED BY\n\nName: {inviter.first_name or 'User'}\nUsername: Not set"
                )
        sections = [
            f"👥 YOUR INVITE STATISTICS\n\nTotal Invites: {count}\n\n"
            + ("\n\n".join(entries) if entries else "No one has joined through your invite link yet.")
        ]
        if inviter_entry:
            sections.append(inviter_entry)
        await q.message.reply_text("\n\n".join(sections))
        return

    if data == "user:bonus":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            if not user:
                await q.message.reply_text("Send /start first.")
                return
            expiry = user.bonus_next_at
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            settings = child_settings(record_id)
            amount = float(settings.get("bonus_amount", 0) or 0)
            if amount <= 0:
                bonus_disabled = True
                already = False
            elif expiry and expiry > utcnow():
                bonus_disabled = False
                already = True
            else:
                bonus_disabled = False
                user.balance = float(user.balance or 0) + amount
                user.bonus_next_at = utcnow() + timedelta(hours=24)
                expiry = user.bonus_next_at
                db.session.commit()
                already = False
        if bonus_disabled:
            await q.edit_message_text("🎁 The daily bonus is currently unavailable.")
            return
        if already:
            await q.edit_message_text("🎁 BONUS ALREADY CLAIMED\n\n⏳ You can try again in: " + remaining_label(expiry))
            return
        sent = await q.edit_message_text(
            f"🎁 BONUS CLAIMED SUCCESSFULLY\n\nAmount added: {child_money(amount)}\n\n⏳ Next bonus in: 24 hours."
        )
        jobs = context.application.bot_data.setdefault("bonus_countdowns", {})
        old = jobs.pop(uid, None)
        if old:
            old.cancel()
        jobs[uid] = asyncio.create_task(child_bonus_countdown(context.bot, q.message.chat_id, sent.message_id, expiry))
        return

    if data == "user:withdraw:new":
        context.user_data["child_state"] = "withdraw_account"
        context.user_data.pop("withdraw_account", None)
        await q.message.reply_text("💳 Enter your withdrawal account.")
        return
    if data == "user:withdraw:saved":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            account = user.saved_withdrawal_account if user else None
        if not account:
            await q.message.reply_text("No saved account was found. Enter your withdrawal account.")
            context.user_data["child_state"] = "withdraw_account"
            return
        context.user_data["withdraw_account"] = account
        context.user_data["child_state"] = "withdraw_amount"
        await q.message.reply_text(f"💸 Enter the amount you would like to withdraw in {CHILD_CURRENCY_NAME.get()} (numbers only).")
        return
    if data in ("user:withdraw:yes", "user:withdraw:no"):
        account = context.user_data.pop("withdraw_account_pending", None)
        if not account:
            await q.message.reply_text("This step expired. Please select Withdraw again.")
            return
        if data.endswith(":yes"):
            with flask_app.app_context():
                user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
                if user:
                    user.saved_withdrawal_account = account
                    db.session.commit()
            await q.message.reply_text("✅ Withdrawal account saved.")
        context.user_data["withdraw_account"] = account
        context.user_data["child_state"] = "withdraw_amount"
        await q.message.reply_text(f"💸 Enter the amount you would like to withdraw in {CHILD_CURRENCY_NAME.get()} (numbers only).")
        return
    if data in ("user:withdraw:confirm", "user:withdraw:decline"):
        preview = context.user_data.pop("withdraw_preview", None)
        if data.endswith(":decline"):
            context.user_data.pop("child_state", None)
            context.user_data.pop("withdraw_account", None)
            await q.edit_message_text("Withdrawal declined. No request was placed.")
            return
        if not preview:
            await q.message.reply_text("Withdrawal preview expired. Please start again.")
            return
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            if not user or float(user.balance or 0) < preview["amount"]:
                await q.message.reply_text("Insufficient available balance.")
                return
            settings=child_settings(record_id)
            payment_channel=settings.get("payment_channel")
            owner=User.query.filter_by(telegram_id=child_admin_id(context)).first()
            owner_is_premium=bool(owner and owner.is_premium)
            payment_destination=int(payment_channel["chat_id"]) if isinstance(payment_channel,dict) and payment_channel.get("chat_id") else None
            # With a Payment Channel configured:
            # OFF = post PENDING directly to the channel; do not ask the owner.
            # ON  = send the request to the owner for a decision; only then post
            #       PAID or REJECTED to the Payment Channel.
            if owner_is_premium and not payment_destination:
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                updated_settings = dict(config.settings or {})
                updated_settings["auto_approve_withdrawals"] = True
                updated_settings.pop("approve_withdrawals", None)
                config.settings = updated_settings
                db.session.commit()
                settings = updated_settings
            if not payment_destination and not owner_is_premium:
                await q.message.reply_text("⚠️ Withdrawal Unavailable. The bot owner must configure a Payment Channel before withdrawals can be requested.")
                return
            owner_review_required = bool(owner_is_premium and settings.get("auto_approve_withdrawals"))
            request_row=BotWithdrawal(bot_id=record_id,bot_user_id=user.id,amount=preview["amount"],
                fee=preview["fee"],net_amount=preview["net"],account=preview["account"],
                status="pending")
            user.balance=float(user.balance or 0)-preview["amount"]
            db.session.add(request_row); db.session.commit()
            request_id=request_row.id
            created_withdrawal=request_row; created_user=user
        context.user_data.pop("child_state", None)
        context.user_data.pop("withdraw_account", None)
        await q.edit_message_text(
            "✅ Withdrawal request submitted.\n\n"
            f"Amount: {child_money(preview['amount'])}\nFee: {child_money(preview['fee'])}\n"
            f"Amount to receive: {child_money(preview['net'])}\nAccount: {preview['account']}\n\n"
            + ("Status: Waiting for your bot owner to approve or reject." if owner_review_required
               else "Status: PENDING — sent to the Payment Channel.")
        )
        try:
            if owner_review_required:
                owner_text=(
                    f"💸 WITHDRAWAL APPROVAL REQUEST\n\nUser ID: {uid}\n"
                    f"Amount: {child_money(preview['amount'])}\nFee: {child_money(preview['fee'])}\n"
                    f"Net Amount: {child_money(preview['net'])}\nWallet: {preview['account']}\n"
                    f"Request ID: {request_id}\n\nChoose Approve or Reject. "
                    "The Payment Channel will receive only the final PAID or REJECTED receipt."
                )
                review_markup = InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Approve",callback_data=f"user:withdrawreview:{request_id}:approve"),
                    InlineKeyboardButton("❌ Decline",callback_data=f"user:withdrawreview:{request_id}:decline")]])
                admin_notice = await context.bot.send_message(
                    chat_id=child_admin_id(context), text=owner_text, reply_markup=review_markup
                )
                with flask_app.app_context():
                    saved_request = db.session.get(BotWithdrawal, request_id)
                    if saved_request:
                        saved_request.admin_message_id = admin_notice.message_id
                        saved_request.admin_chat_id = admin_notice.chat_id
                        db.session.commit()
            elif payment_destination:
                try:
                    await send_withdrawal_status(
                        context.bot, payment_destination, "pending",
                        created_withdrawal, created_user, context
                    )
                except Exception as exc:
                    log.exception("Could not send pending receipt to payment channel for withdrawal %s", request_id)
                    try:
                        await context.bot.send_message(
                            chat_id=child_admin_id(context),
                            text=f"⚠️ Withdrawal WD-{request_id} was recorded as PENDING, but its pending receipt could not be sent to the configured Payment Channel. Telegram error: {str(exc)[:700]}\\n\\nCheck that this bot is still an administrator in the channel and can post messages."
                        )
                    except Exception:
                        log.exception("Could not notify owner about failed pending payment-channel delivery for withdrawal %s", request_id)
                await context.bot.send_message(
                    chat_id=uid,
                    text="⏳ Your withdrawal request is PENDING and has been sent to the Payment Channel."
                )
        except Exception:
            log.exception("Could not route created-bot withdrawal notification")
        return

    if data.startswith("user:task:"):
        try:
            index = int(data.rsplit(":", 1)[1])
            tasks = context.application.bot_data.get("user_tasks", [])
            task = tasks[index]
        except (ValueError, IndexError):
            await q.message.reply_text("This task is no longer available.")
            return
        description = str(task.get("description", "No description provided."))
        link = str(task.get("link", "")).strip()
        reward = child_money(task.get("reward", 0))
        buttons = [[InlineKeyboardButton("Open Task", url=link)]] if link.startswith(("https://", "http://")) else []
        await q.message.reply_text(
            f"📋 {str(task.get('title', 'Task'))[:100]}\n\n{description[:2500]}\n\nReward: {reward}",
            reply_markup=InlineKeyboardMarkup(buttons) if buttons else None
        )


async def child_support_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.from_user.id != child_admin_id(context):
        await query.answer("Only this bot's owner can reply.", show_alert=True)
        return
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[1] != "reply" or not parts[2].isdigit():
        return
    context.user_data["child_state"] = "support_reply"
    context.user_data["support_reply_user_id"] = int(parts[2])
    await query.message.reply_text("↩️ Type your reply to this user. It will be delivered privately by this bot.")


async def send_reuploaded_broadcast(bot, recipient_id, message):
    """Re-upload broadcast content as a fresh message, without forwarding attribution."""
    caption = message.caption
    caption_entities = message.caption_entities
    media_specs = (
        ("photo", "send_photo", lambda m: m.photo[-1] if m.photo else None),
        ("video", "send_video", lambda m: m.video),
        ("document", "send_document", lambda m: m.document),
        ("audio", "send_audio", lambda m: m.audio),
        ("voice", "send_voice", lambda m: m.voice),
        ("animation", "send_animation", lambda m: m.animation),
        ("video_note", "send_video_note", lambda m: m.video_note),
        ("sticker", "send_sticker", lambda m: m.sticker),
    )
    for media_type, method_name, getter in media_specs:
        media = getter(message)
        if media is None:
            continue
        telegram_file = await bot.get_file(media.file_id)
        content = await telegram_file.download_as_bytearray()
        upload = BytesIO(bytes(content))
        upload.name = getattr(media, "file_name", None) or f"broadcast.{getattr(media, 'file_unique_id', 'bin')}"
        method = getattr(bot, method_name)
        kwargs = {"chat_id": recipient_id, media_type: upload}
        if media_type not in ("video_note", "sticker") and caption:
            kwargs["caption"] = caption
            if caption_entities:
                kwargs["caption_entities"] = caption_entities
        await method(**kwargs)
        return

    if message.text is not None:
        await bot.send_message(
            chat_id=recipient_id,
            text=message.text,
            entities=message.entities,
        )
        return
    if message.contact:
        await bot.send_contact(
            chat_id=recipient_id,
            phone_number=message.contact.phone_number,
            first_name=message.contact.first_name,
            last_name=message.contact.last_name or None,
            vcard=message.contact.vcard or None,
        )
        return
    if message.location:
        await bot.send_location(
            chat_id=recipient_id,
            latitude=message.location.latitude,
            longitude=message.location.longitude,
            horizontal_accuracy=message.location.horizontal_accuracy,
        )
        return
    if message.venue:
        venue = message.venue
        await bot.send_venue(
            chat_id=recipient_id,
            latitude=venue.location.latitude,
            longitude=venue.location.longitude,
            title=venue.title,
            address=venue.address,
            foursquare_id=venue.foursquare_id,
            foursquare_type=venue.foursquare_type,
            google_place_id=venue.google_place_id,
            google_place_type=venue.google_place_type,
        )
        return
    if message.poll:
        poll = message.poll
        await bot.send_poll(
            chat_id=recipient_id,
            question=poll.question,
            options=[option.text for option in poll.options],
            is_anonymous=poll.is_anonymous,
            type=poll.type,
            allows_multiple_answers=poll.allows_multiple_answers,
            correct_option_id=poll.correct_option_id,
            explanation=poll.explanation,
        )
        return
    if message.dice:
        await bot.send_dice(chat_id=recipient_id, emoji=message.dice.emoji)
        return
    raise ValueError("This message type cannot be re-uploaded by the bot.")


async def child_user_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_message:
        return
    text = (update.effective_message.text or update.effective_message.caption or "").strip()
    record_id = int(context.application.bot_data.get("botworld_record_id", 0))
    child_set_currency_context(record_id)
    uid = update.effective_user.id
    owner_id = child_admin_id(context)
    state = context.user_data.get("child_state")
    if state == "task_submit_photo":
        task_key = str(context.user_data.get("task_submit_key") or "")
        if not update.effective_message.photo:
            await update.effective_message.reply_text("Please send a photo or screenshot as proof. The task has not been submitted yet.")
            return
        with flask_app.app_context():
            settings = child_settings(record_id)
            task = next((t for t in child_all_tasks(settings) if str(t.get("key")) == task_key), None)
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            completion = BotTaskCompletion.query.filter_by(bot_id=record_id, task_key=task_key, telegram_id=uid).first() if task else None
            if not task or not user or (completion and completion.status in ("approved", "pending")):
                task = None
            else:
                if not completion:
                    completion = BotTaskCompletion(bot_id=record_id, task_key=task_key, bot_user_id=user.id, telegram_id=uid, status="pending", reward=task.get("reward", 0))
                    db.session.add(completion)
                else:
                    completion.status = "pending"
                    completion.reward = task.get("reward", 0)
                db.session.commit()
                completion_id = completion.id
                title, reward = task.get("title", "Task"), task.get("reward", 0)
        context.user_data.pop("child_state", None)
        context.user_data.pop("task_submit_key", None)
        if not task:
            await update.effective_message.reply_text("This task is already approved, awaiting approval, or no longer available.")
            return
        caption = (
            "📨 TASK APPROVAL REQUEST\n\n"
            f"Task: {title}\n"
            f"User: {update.effective_user.full_name}\n"
            f"Username: @{update.effective_user.username if update.effective_user.username else 'Not set'}\n"
            f"Telegram ID: {uid}\nReward: {child_money(reward)}"
        )
        try:
            await context.bot.send_photo(
                chat_id=owner_id, photo=update.effective_message.photo[-1].file_id, caption=caption,
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Approve", callback_data=f"user:taskreview:{completion_id}:approve"),
                    InlineKeyboardButton("❌ Decline", callback_data=f"user:taskreview:{completion_id}:reject")
                ]])
            )
        except Exception:
            log.exception("Could not deliver task proof to admin")
            with flask_app.app_context():
                failed = db.session.get(BotTaskCompletion, completion_id)
                if failed and failed.status == "pending":
                    failed.status = "rejected"
                    db.session.commit()
            await update.effective_message.reply_text("The proof could not be delivered to the admin. Please submit the task again.")
            return
        await update.effective_message.reply_text("📨 Your photo proof has been submitted. Please wait for the admin's decision.")
        return

    if state == "task_decline_reason":
        if uid != owner_id:
            context.user_data.pop("child_state", None)
            return
        reason = text.strip()
        if not reason:
            await update.effective_message.reply_text("Enter a reason for declining this task.")
            return
        if len(reason) > 1000:
            await update.effective_message.reply_text("Please keep the decline reason under 1000 characters.")
            return
        completion_id = context.user_data.get("task_decline_completion_id")
        with flask_app.app_context():
            completion = db.session.get(BotTaskCompletion, int(completion_id)) if completion_id else None
            if not completion or completion.bot_id != record_id or completion.status != "pending":
                completion = None
            if completion:
                completion.status = "rejected"
                target_id = int(completion.telegram_id)
                db.session.commit()
        if not completion:
            await update.effective_message.reply_text("This task request has already been handled.")
        else:
            try:
                await context.bot.send_message(target_id, f"❌ Your task was declined.\nReason: {reason}\n\nYou can correct the issue and submit the task again.")
            except Exception:
                log.exception("Could not notify task submitter about decline")
            admin_chat_id = context.user_data.get("task_decline_admin_chat_id")
            admin_message_id = context.user_data.get("task_decline_admin_message_id")
            original_caption = context.user_data.get("task_decline_admin_caption", "TASK APPROVAL REQUEST")
            if admin_chat_id and admin_message_id:
                try:
                    await context.bot.edit_message_caption(
                        chat_id=int(admin_chat_id), message_id=int(admin_message_id),
                        caption=original_caption + f"\n\n❌ STATUS: DECLINED\nReason: {reason}",
                        reply_markup=None
                    )
                except Exception as exc:
                    log.warning("Could not update declined task review message: %s", str(exc)[:160])
            await update.effective_message.reply_text("Task declined. The user can submit it again.")
        for key_name in ("child_state", "task_decline_completion_id", "task_decline_admin_chat_id", "task_decline_admin_message_id", "task_decline_admin_caption"):
            context.user_data.pop(key_name, None)
        return

    if state == "withdrawal_decline_reason":
        if uid != owner_id:
            context.user_data.pop("child_state", None)
            return
        reason = text.strip()
        if not reason:
            await update.effective_message.reply_text("Please enter a reason for declining this withdrawal.")
            return
        if len(reason) > 1000:
            await update.effective_message.reply_text("Please keep the decline reason under 1000 characters.")
            return
        withdrawal_id = context.user_data.get("withdrawal_decline_id")
        with flask_app.app_context():
            row = db.session.get(BotWithdrawal, int(withdrawal_id)) if withdrawal_id else None
            if not row or row.bot_id != record_id or row.status != "pending":
                row = None
            if row:
                user = db.session.get(BotUser, row.bot_user_id)
                target_id = int(user.telegram_id) if user else None
                if user:
                    from decimal import Decimal
                    user.balance = Decimal(str(user.balance or 0)) + Decimal(str(row.amount or 0))
                row.status = "rejected"
                db.session.commit()
        if not row:
            await update.effective_message.reply_text("This withdrawal has already been handled.")
        else:
            with flask_app.app_context():
                channel = child_settings(record_id).get("payment_channel")
                owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
                owner_is_premium = bool(owner and owner.is_premium)
            if isinstance(channel, dict) and channel.get("chat_id"):
                try:
                    await send_withdrawal_status(
                        context.bot, int(channel["chat_id"]), "rejected", row, user, context, reason
                    )
                except Exception as exc:
                    log.exception("Could not send rejected receipt to payment channel for withdrawal %s", withdrawal_id)
                    try:
                        await context.bot.send_message(
                            chat_id=child_admin_id(context),
                            text=f"⚠️ Withdrawal WD-{withdrawal_id} was rejected, but its rejection receipt could not be sent to the configured Payment Channel. Telegram error: {str(exc)[:700]}\n\nCheck that this bot is still an administrator in the channel and can post messages."
                        )
                    except Exception:
                        log.exception("Could not notify owner about failed rejection-channel delivery for withdrawal %s", withdrawal_id)
            if target_id:
                try:
                    notice = ("❌ Your withdrawal was declined. The amount has been returned to your balance. Reason: " + reason
                              if isinstance(channel, dict) and channel.get("chat_id")
                              else "❌ Your withdrawal was declined. The amount has been returned to your balance.")
                    await context.bot.send_message(chat_id=target_id, text=notice)
                except Exception as exc:
                    log.warning("Could not notify user %s about declined withdrawal %s: %s",
                                target_id, withdrawal_id, str(exc)[:180])
            admin_chat_id = context.user_data.get("withdrawal_admin_chat_id")
            admin_message_id = context.user_data.get("withdrawal_admin_message_id")
            original = context.user_data.get("withdrawal_admin_message_text", "WITHDRAWAL APPROVAL REQUEST")
            if admin_chat_id and admin_message_id:
                try:
                    await context.bot.edit_message_text(
                        chat_id=int(admin_chat_id),
                        message_id=int(admin_message_id),
                        text=original + f"\n\n❌ STATUS: DECLINED\nReason: {reason}",
                        reply_markup=None
                    )
                except Exception as exc:
                    log.warning("Could not update declined withdrawal review message: %s", str(exc)[:160])
        for key in ("child_state", "withdrawal_decline_id", "withdrawal_admin_message_id",
                    "withdrawal_admin_chat_id", "withdrawal_admin_message_text"):
            context.user_data.pop(key, None)
        return
    if uid != owner_id:
        with flask_app.app_context():
            runtime_settings = child_settings(record_id)
            identity_user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            needs_verification = (
                runtime_settings.get("verification_enabled", False) is True
                and runtime_settings.get("allow_unverified_users", False) is not True
                and identity_user is not None
                and not identity_user.identity_verified
            )
        if runtime_settings.get("bot_active", True) is False:
            await update.effective_message.reply_text("This bot is currently stopped by its owner.")
            return
        if needs_verification:
            await update.effective_message.reply_text("🔐 Account verification is required. Send /start and complete the verification step.")
            return
    if not state:
        with flask_app.app_context():
            menu_settings_for_text = child_settings(record_id)
        labels = dict(menu_settings_for_text.get("menu_labels") or {})
        for key, (default_label, _) in CHILD_MENU_ITEMS.items():
            if labels.get(key) == text:
                text = default_label
                break
    if uid != owner_id and state and child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
        await child_admin_log(context, uid, "Submitted " + state.replace("_", " ").replace(":", " ").title())

    if await child_security_gate(update, context):
        return

    if (uid == owner_id or (state and child_admin_allowed(context, uid, child_admin_permission_for_state(state)))) and text.lower() in {"cancel", "❌ cancel", "/cancel", "⬅️ user menu"}:
        context.user_data.pop("child_state", None)
        context.user_data.pop("earning_pending_gift_code", None)
        context.user_data.pop("earning_pending_gift_max", None)
        context.user_data.pop("pending_channel_title", None)
        await update.effective_message.reply_text(
            "Action cancelled. Returning to the user menu.",
            reply_markup=child_user_keyboard()
        )
        return

    if state and state.startswith("config_rename:"):
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        _, kind, key = state.split(":", 2)
        if text == "⬅️ Back":
            with flask_app.app_context(): settings = child_settings(record_id)
            style = settings.get("menu_style", "keypad")
            if style == "keypad":
                context.user_data["child_state"] = f"config_item_action:{kind}:{key}"
                await update.effective_message.reply_text(
                    f"⚙️ {child_config_item_label(settings, key, kind)}\n\nWhat would you like to do?",
                    reply_markup=child_config_item_action_keyboard(settings, kind, key, "keypad"))
            else:
                context.user_data["child_state"] = None
                await update.effective_message.reply_text("Use the inline Back button to return to the menu item.")
            return
        if kind not in ("keypad", "inline") or key not in CHILD_MENU_ITEMS or not text or len(text) > 48:
            await update.effective_message.reply_text("Enter a menu name between 1 and 48 characters."); return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
            settings = dict(config.settings or {}); labels = dict(settings.get("menu_labels") or {}); labels[key] = text
            settings["menu_labels"] = labels
            removed_key = "removed_menu_items" if kind == "keypad" else "removed_inline_menu_items"
            removed = set(settings.get(removed_key) or []); removed.discard(key); settings[removed_key] = sorted(removed)
            config.settings = settings; db.session.commit()
        context.user_data.pop("child_state", None)
        with flask_app.app_context(): settings = child_settings(record_id)
        await update.effective_message.reply_text("↻ Main Menu refreshed.", reply_markup=child_user_keyboard(settings))
        await update.effective_message.reply_text("✅ Main menu item renamed. Choose another item to edit.",
            reply_markup=child_config_items_keyboard(settings, "keypad"))
        return

    if state == "config_root":
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        if text == "🏠 Main Menu":
            context.user_data["child_state"] = None
            with flask_app.app_context(): settings = child_settings(record_id)
            style = settings.get("menu_style", "keypad")
            kind = "keypad" if style == "keypad" else "inline"
            await update.effective_message.reply_text(
                "🏠 MAIN MENU CONFIGURATION\n\nChoose an item to edit. Removed items are marked ❌ and can be added back.",
                reply_markup=child_config_items_keyboard(settings, kind))
        elif text == "💳 Payment Watermark":
            context.user_data["child_state"] = "config_watermark_menu"
            with flask_app.app_context(): settings = child_settings(record_id)
            current = "Removed" if settings.get("payment_watermark_removed") else child_payment_watermark(settings)
            await update.effective_message.reply_text(
                f"💳 PAYMENT WATERMARK\n\nCurrent watermark: {current}",
                reply_markup=child_config_watermark_keyboard("keypad"))
        elif text == "⬅️ Admin Panel":
            context.user_data.pop("child_state", None)
            await update.effective_message.reply_text("Returning to Admin Panel.", reply_markup=child_admin_panel_keyboard(context, uid))
        return

    if state == "config_menu_items":
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        if text == "⬅️ Back":
            context.user_data["child_state"] = "config_root"
            with flask_app.app_context(): settings = child_settings(record_id)
            await update.effective_message.reply_text("⚙️ CONFIGURATION\n\nWhat would you like to configure?",
                reply_markup=child_config_root_keyboard("keypad"))
            return
        with flask_app.app_context(): settings = child_settings(record_id)
        keys = ["account", "invite", "tasks", "bonus", "gift", "withdraw", "support", "statistics"]
        selected = next((key for key in keys if text == child_config_item_label(settings, key, "keypad")), None)
        if not selected:
            return
        context.user_data["child_state"] = f"config_item_action:keypad:{selected}"
        await update.effective_message.reply_text(
            f"⚙️ {child_config_item_label(settings, selected, 'keypad')}\n\nWhat would you like to do?",
            reply_markup=child_config_item_action_keyboard(settings, "keypad", selected, "keypad"))
        return

    if state and state.startswith("config_item_action:"):
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        _, kind, key = state.split(":", 2)
        if text == "⬅️ Back":
            context.user_data["child_state"] = "config_menu_items"
            with flask_app.app_context(): settings = child_settings(record_id)
            await update.effective_message.reply_text("🏠 MAIN MENU CONFIGURATION\n\nChoose an item. Removed items are marked ❌ and can be added back.",
                reply_markup=child_config_items_keyboard(settings, kind, "keypad"))
            return
        if text == "✏️ Rename":
            context.user_data["child_state"] = f"config_rename:{kind}:{key}"
            await update.effective_message.reply_text("✏️ RENAME MENU ITEM\n\nEnter the new name (maximum 48 characters).",
                reply_markup=ReplyKeyboardMarkup([["⬅️ Back"]], resize_keyboard=True, is_persistent=True))
            return
        if text in ("🗑 Remove", "➕ Add"):
            field = "removed_menu_items" if kind == "keypad" else "removed_inline_menu_items"
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
                settings = dict(config.settings or {}); removed = set(settings.get(field) or [])
                if key in removed: removed.remove(key); action = "added"
                else: removed.add(key); action = "removed"
                settings[field] = sorted(removed); config.settings = settings; db.session.commit()
            context.user_data["child_state"] = "config_menu_items"
            await update.effective_message.reply_text(
                f"✅ Menu item {action}.",
                reply_markup=child_config_items_keyboard(settings, kind, "keypad"))
            return
        return

    if state == "config_watermark_menu":
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        if text == "✏️ Set Created By Username":
            context.user_data["child_state"] = "config_watermark_username"
            await update.effective_message.reply_text("Enter the username to show after Created By (for example @YourBotUsername).",
                reply_markup=ReplyKeyboardMarkup([["⬅️ Back"]], resize_keyboard=True, is_persistent=True))
        elif text == "🗑 Remove Payment Watermark":
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
                settings = dict(config.settings or {}); settings["payment_watermark_removed"] = True
                settings.pop("payment_watermark_username", None); config.settings = settings; db.session.commit()
            await update.effective_message.reply_text("✅ Payment watermark removed. The Created By line will no longer appear.",
                reply_markup=child_config_watermark_keyboard("keypad"))
        elif text == "⬅️ Configuration":
            context.user_data["child_state"] = "config_root"
            await update.effective_message.reply_text("⚙️ CONFIGURATION\n\nWhat would you like to configure?",
                reply_markup=child_config_root_keyboard("keypad"))
        return

    if state == "config_rename:keypad" or (state and state.startswith("config_rename:")):
        if text == "⬅️ Back":
            _, kind, key = state.split(":", 2)
            with flask_app.app_context(): settings = child_settings(record_id)
            style = settings.get("menu_style", "keypad")
            if style == "inline":
                context.user_data["child_state"] = None
                await update.effective_message.reply_text("Use the inline Back button to return to the menu item.")
            else:
                context.user_data["child_state"] = f"config_item_action:{kind}:{key}"
                await update.effective_message.reply_text(f"⚙️ {child_config_item_label(settings, key, kind)}\n\nWhat would you like to do?",
                    reply_markup=child_config_item_action_keyboard(settings, kind, key, "keypad"))
            return

    if state == "config_watermark_username" and text == "⬅️ Back":
        with flask_app.app_context(): settings = child_settings(record_id)
        style = settings.get("menu_style", "keypad")
        current = "Removed" if settings.get("payment_watermark_removed") else child_payment_watermark(settings)
        if style == "inline":
            context.user_data["child_state"] = None
            await update.effective_message.reply_text("Use the inline Back button to return to Payment Watermark.")
        else:
            context.user_data["child_state"] = "config_watermark_menu"
            await update.effective_message.reply_text(f"💳 PAYMENT WATERMARK\n\nCurrent watermark: {current}",
                reply_markup=child_config_watermark_keyboard("keypad"))
        return

    if state == "config_watermark_username":
        if uid != owner_id:
            context.user_data.pop("child_state", None); return
        username = text.strip()
        if not re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", username):
            await update.effective_message.reply_text("Enter a valid Telegram username, with or without @."); return
        username = "@" + username.lstrip("@")
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config = BotConfiguration(bot_id=record_id, settings={}); db.session.add(config)
            settings = dict(config.settings or {}); settings["payment_watermark_username"] = username
            settings["payment_watermark_removed"] = False; config.settings = settings; db.session.commit()
        with flask_app.app_context(): style = child_settings(record_id).get("menu_style", "keypad")
        context.user_data["child_state"] = "config_watermark_menu" if style == "keypad" else None
        back_markup = (InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Payment Watermark", callback_data="user:config:watermark")]])
                       if style == "inline" else child_config_watermark_keyboard("keypad"))
        await update.effective_message.reply_text(f"✅ Payment watermark set to {username}.", reply_markup=back_markup)
        return

    if state == "admin_add_id":
        if uid != owner_id:
            context.user_data.pop("child_state", None)
            return
        if not re.fullmatch(r"\d{3,20}", text):
            await update.effective_message.reply_text("Enter a valid Telegram user ID using digits only.")
            return
        target_id=int(text)
        with flask_app.app_context():
            target_user=BotUser.query.filter_by(bot_id=record_id,telegram_id=target_id).first()
            existing=BotAdmin.query.filter_by(bot_id=record_id,telegram_id=target_id).first()
            if target_id==owner_id:
                result="The bot owner already has full access."
            elif not target_user:
                result="That user has not started this bot yet. Ask them to open the bot first."
            elif existing:
                result="That user is already an admin."
            else:
                db.session.add(BotAdmin(bot_id=record_id,telegram_id=target_id,permissions={key: False for key, _ in ADMIN_PERMISSION_LABELS}))
                db.session.commit()
                result="Admin added successfully. All Admin Panel permissions are denied by default. Allow the controls you want them to use."
        context.user_data.pop("child_state",None)
        await update.effective_message.reply_text(result,reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Admin Management",callback_data="user:admin_manage:open")]]))
        return

    if state == "admin_broadcast_message":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        context.user_data.pop("child_state", None)
        with flask_app.app_context():
            recipient_ids = {
                int(user.telegram_id)
                for user in BotUser.query.filter_by(bot_id=record_id).all()
            }
            # The owner is always a recipient, even if they are not yet in BotUser.
            recipient_ids.add(int(owner_id))
            recipients = sorted(recipient_ids)
        sent_count = 0
        failed_count = 0
        for recipient_id in recipients:
            try:
                await send_reuploaded_broadcast(
                    context.bot, recipient_id, update.effective_message
                )
                sent_count += 1
            except Exception as exc:
                failed_count += 1
                log.info("Broadcast re-upload failed: bot=%s recipient=%s error=%s",
                         record_id, recipient_id, str(exc)[:160])
            await asyncio.sleep(0.05)
        total = len(recipients)
        await context.bot.send_message(
            chat_id=uid,
            text=(
                "📢 BROADCAST STATISTICS\n\n"
                f"👥 Total recipients: {total}\n"
                f"✅ Successfully sent: {sent_count}\n"
                f"❌ Failed: {failed_count}"
            )
        )
        return

    if state in ("balance_add_user", "balance_deduct_user", "balance_check_user"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        if not re.fullmatch(r"\d{3,20}", text):
            await update.effective_message.reply_text("Enter a valid Telegram user ID using digits only.")
            return
        with flask_app.app_context():
            target = BotUser.query.filter_by(bot_id=record_id, telegram_id=int(text)).first()
            if not target:
                await update.effective_message.reply_text("That user was not found in this created bot. Check the Telegram ID and try again.")
                return
            if state == "balance_check_user":
                from decimal import Decimal
                referrals = BotUser.query.filter_by(bot_id=record_id, referred_by=target.id).count()
                withdrawals = BotWithdrawal.query.filter_by(bot_id=record_id, bot_user_id=target.id).all()
                gross_withdrawn = sum((Decimal(str(w.amount or 0)) for w in withdrawals), Decimal("0"))
                net_withdrawn = sum((Decimal(str(w.net_amount or 0)) for w in withdrawals if w.status == "approved"), Decimal("0"))
                pending_withdrawals = sum(1 for w in withdrawals if w.status == "pending")
                details = (
                    "🔎 USER BALANCE DETAILS\n\n"
                    f"Name: {target.first_name or 'Unknown'}\nUsername: {'@' + target.username if target.username else 'Not set'}\n"
                    f"Telegram ID: {target.telegram_id}\n"
                    f"Balance: {child_money(target.balance or Decimal('0'))}\n"
                    f"Total referrals: {referrals}\n"
                    f"Total withdrawal requests: {len(withdrawals)}\n"
                    f"Pending withdrawals: {pending_withdrawals}\n"
                    f"Total withdrawal amount: {child_money(gross_withdrawn)}\n"
                    f"Net amount paid on approved withdrawals: {child_money(net_withdrawn)}"
                )
                context.user_data.pop("child_state", None)
            else:
                context.user_data["balance_target_user_id"] = target.id
                context.user_data["child_state"] = "balance_add_amount" if state == "balance_add_user" else "balance_deduct_amount"
                details = (
                    f"User: {target.first_name or 'Unknown'} (ID: {target.telegram_id})\n"
                    f"Current balance: {child_money(target.balance or 0)}\n\n"
                    + (f"Enter the amount to add in {CHILD_CURRENCY_NAME.get()} (numbers only)." if state == "balance_add_user" else f"Enter the amount to deduct in {CHILD_CURRENCY_NAME.get()} (numbers only).")
                )
        await update.effective_message.reply_text(details)
        if state == "balance_check_user":
            await show_child_balance_settings(update.effective_message)
        return

    if state in ("balance_add_amount", "balance_deduct_amount"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            context.user_data.pop("balance_target_user_id", None)
            return
        from decimal import Decimal, InvalidOperation
        try:
            if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", text.strip()):
                raise InvalidOperation()
            amount = Decimal(text.strip()).quantize(Decimal("0.01"))
            if not amount.is_finite() or amount <= 0:
                raise InvalidOperation()
        except (InvalidOperation, ValueError):
            await update.effective_message.reply_text("Enter a valid amount greater than zero.")
            return
        target_id = context.user_data.get("balance_target_user_id")
        with flask_app.app_context():
            target = db.session.get(BotUser, int(target_id)) if target_id else None
            if not target or target.bot_id != record_id:
                context.user_data.pop("child_state", None)
                context.user_data.pop("balance_target_user_id", None)
                await update.effective_message.reply_text("The selected user could not be found. Start again.")
                return
            current = Decimal(str(target.balance or 0))
            if state == "balance_deduct_amount" and amount > current:
                await update.effective_message.reply_text(
                    f"❌ Insufficient balance.\nCurrent balance: {child_money(current)}\nMaximum you can deduct: {child_money(current)}. Enter a smaller amount."
                )
                return
            target.balance = current + amount if state == "balance_add_amount" else current - amount
            new_balance = target.balance
            target_telegram_id = target.telegram_id
            db.session.commit()
        action_label = "added to" if state == "balance_add_amount" else "deducted from"
        try:
            await context.bot.send_message(
                chat_id=int(target_telegram_id),
                text=(f"💰 BALANCE {'CREDITED' if state == 'balance_add_amount' else 'DEBITED'}\n\n"
                      f"{child_money(amount)} has been {action_label} your balance.\n"
                      f"New balance: {child_money(new_balance)}")
            )
        except Exception as exc:
            log.info("Could not notify user %s about balance adjustment: %s", target_telegram_id, str(exc)[:160])
        context.user_data.pop("child_state", None)
        context.user_data.pop("balance_target_user_id", None)
        await update.effective_message.reply_text(
            f"✅ {child_money(amount)} {action_label} the user's balance.\nUser ID: {target_telegram_id}\nNew balance: {child_money(new_balance)}"
        )
        await show_child_balance_settings(update.effective_message)
        return

    if state == "earning_currency":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        currency_name = " ".join(text.strip().split())
        if not 2 <= len(currency_name) <= 60 or any(ch in currency_name for ch in "|\n\r"):
            await update.effective_message.reply_text(
                "Enter only the currency name, for example Naira, Dollar, USDT, Euro or Bitcoin."
            )
            return
        resolved_name, currency_code, currency_symbol = resolve_child_currency_name(currency_name)
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            values = dict(config.settings or {})
            values["currency_name"] = currency_name
            values["currency_code"] = currency_code
            values["currency_symbol"] = currency_symbol
            config.settings = values
            db.session.commit()
        context.user_data.pop("child_state", None)
        child_set_currency_context(record_id)
        await update.effective_message.reply_text("Currency set successfully.")
        return

    if state and state.startswith("earning_set:"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        key = state.split(":", 1)[1]
        try:
            numeric_text = text.strip()
            if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", numeric_text):
                raise ValueError()
            value = float(numeric_text)
            if not (value >= 0 and value < float("inf")) or (key == "withdrawal_percentage" and value > 100):
                raise ValueError()
        except (TypeError, ValueError):
            await update.effective_message.reply_text("Enter a valid non-negative number. Percentage must be between 0 and 100.")
            return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            values = dict(config.settings or {})
            if key == "minimum_withdrawal" and value and values.get("maximum_withdrawal") and value > float(values["maximum_withdrawal"]):
                await update.effective_message.reply_text("Minimum withdrawal cannot be greater than the current maximum.")
                return
            if key == "maximum_withdrawal" and value and values.get("minimum_withdrawal") and value < float(values["minimum_withdrawal"]):
                await update.effective_message.reply_text("Maximum withdrawal cannot be less than the current minimum.")
                return
            if key == "withdrawal_fee" and value > 0 and float(values.get("withdrawal_percentage") or 0) > 0:
                await update.effective_message.reply_text(
                    "⛔ Withdrawal Percentage is already selected. You can choose only ONE: fixed Withdrawal Fee OR Withdrawal Percentage.\n"
                    "Remove Withdrawal Percentage first if you want to set a fixed fee."
                )
                return
            if key == "withdrawal_percentage" and value > 0 and float(values.get("withdrawal_fee") or 0) > 0:
                await update.effective_message.reply_text(
                    "⛔ Fixed Withdrawal Fee is already selected. You can choose only ONE: fixed Withdrawal Fee OR Withdrawal Percentage.\n"
                    "Remove Withdrawal Fee first if you want to set a percentage."
                )
                return
            values[key] = value
            config.settings = values
            db.session.commit()
        context.user_data.pop("child_state", None)
        await update.effective_message.reply_text("✅ Earning setting updated.")
        await show_child_earning_settings(update.effective_message, record_id)
        return

    if state == "earning_gift_code":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        code = text.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{4,32}", code):
            await update.effective_message.reply_text("Use 4–32 letters, numbers, hyphens or underscores.")
            return
        with flask_app.app_context():
            exists = GiftCode.query.filter(db.func.upper(GiftCode.code) == code).first()
        if exists:
            await update.effective_message.reply_text("That gift code already exists. Enter a different code.")
            return
        context.user_data["earning_pending_gift_code"] = code
        context.user_data["child_state"] = "earning_gift_max_uses"
        await update.effective_message.reply_text("Enter the maximum number of users who can redeem this code.")
        return

    if state == "earning_gift_max_uses":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        try:
            maximum = int(text)
            if not 1 <= maximum <= 100000: raise ValueError()
        except ValueError:
            await update.effective_message.reply_text("Enter a whole number from 1 to 100000.")
            return
        context.user_data["earning_pending_gift_max"] = maximum
        context.user_data["child_state"] = "earning_gift_amount"
        await update.effective_message.reply_text(
            f"Enter the reward amount in {CHILD_CURRENCY_NAME.get()} (numbers only; decimals allowed)."
        )
        return

    if state == "earning_gift_amount":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        try:
            if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", text.strip()):
                raise ValueError()
            amount = round(float(text.strip()), 2)
            if amount < 0 or amount >= 1000000000000: raise ValueError()
        except ValueError:
            await update.effective_message.reply_text("Enter a valid reward amount (0 or greater).")
            return
        code = context.user_data.pop("earning_pending_gift_code", None)
        maximum = context.user_data.pop("earning_pending_gift_max", None)
        context.user_data.pop("child_state", None)
        if not code or not maximum:
            await update.effective_message.reply_text("Gift-code setup expired. Start again.")
            return
        with flask_app.app_context():
            if GiftCode.query.filter(db.func.upper(GiftCode.code) == code).first():
                await update.effective_message.reply_text("That gift code already exists. Start again.")
                return
            db.session.add(GiftCode(code=code, max_uses=maximum, amount=amount, bot_id=record_id))
            db.session.commit()
        await update.effective_message.reply_text(f"✅ Gift code {code} created for this bot.\nMaximum users: {maximum}\nReward: {child_money(amount)}")
        await show_child_earning_settings(update.effective_message, record_id)
        return

    if state and state.startswith("task_add_"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            context.user_data.pop("pending_task", None)
            return
        pending = dict(context.user_data.get("pending_task") or {})
        kind = pending.get("kind")
        if state.endswith("_title"):
            if not text or len(text) > 120:
                await update.effective_message.reply_text("Enter a task title up to 120 characters.")
                return
            pending["title"] = text
            context.user_data["pending_task"] = pending
            context.user_data["child_state"] = state.replace("_title", "_description")
            await update.effective_message.reply_text("Enter the task description.")
            return
        if state.endswith("_description"):
            if not text or len(text) > 2500:
                await update.effective_message.reply_text("Enter a description up to 2,500 characters.")
                return
            pending["description"] = text
            context.user_data["pending_task"] = pending
            context.user_data["child_state"] = state.replace("_description", "_link")
            await update.effective_message.reply_text("Enter the task link. For auto-approve tasks, the bot must be an administrator of that Telegram channel.")
            return
        if state.endswith("_link"):
            if not re.match(r"^https?://", text, re.I):
                await update.effective_message.reply_text("Enter a valid link beginning with https:// or http://.")
                return
            if kind == "auto":
                try:
                    channel = await resolve_child_admin_channel(context.bot, text)
                except Exception as exc:
                    await update.effective_message.reply_text(f"❌ {str(exc)[:250]}")
                    return
                pending.update({"link": channel["link"], "chat_id": int(channel["chat_id"])})
            else:
                pending["link"] = text
            context.user_data["pending_task"] = pending
            context.user_data["child_state"] = f"task_add_{kind}_reward"
            await update.effective_message.reply_text(f"Enter the task reward amount in {CHILD_CURRENCY_NAME.get()} (numbers only). Enter 0 for no reward.")
            return
        if state.endswith("_reward"):
            try:
                if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", text.strip()):
                    raise ValueError()
                reward = round(float(text.strip()), 2)
                if reward < 0 or reward >= 1000000000000:
                    raise ValueError()
            except ValueError:
                await update.effective_message.reply_text("Enter a valid reward amount (0 or greater).")
                return
            pending.update({"reward": reward, "key": uuid.uuid4().hex[:16], "kind": kind})
            with flask_app.app_context():
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                settings = dict(config.settings or {})
                field = "tasks" if kind == "normal" else "auto_approve_tasks"
                tasks = list(settings.get(field, []) or [])
                tasks.append(pending)
                settings[field] = tasks
                config.settings = settings
                db.session.commit()
            context.user_data.pop("child_state", None)
            context.user_data.pop("pending_task", None)
            await update.effective_message.reply_text("✅ Task added successfully.")
            await show_child_task_settings(update.effective_message, context)
            return

    if state == "task_withdrawal_count":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        try:
            required = int(text)
        except ValueError:
            await update.effective_message.reply_text("Enter a whole number greater than zero.")
            return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            settings = dict(config.settings or {}) if config else {}
            available = len(child_all_tasks(settings))
        if required < 1 or required > available:
            await update.effective_message.reply_text(f"Enter a number from 1 to {available}. The requirement cannot exceed the number of available tasks.")
            return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            settings.update({"task_before_withdrawal_enabled": True, "task_before_withdrawal_count": required})
            config.settings = settings
            db.session.commit()
        context.user_data.pop("child_state", None)
        await update.effective_message.reply_text(f"✅ Task Before Withdrawal enabled. Users must complete {required} approved task(s).")
        await show_child_task_settings(update.effective_message, context)
        return

    if state in ("channel_add_force_title", "channel_add_normal_title"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        if len(text) > 120:
            await update.effective_message.reply_text("Please enter a channel title under 120 characters.")
            return
        context.user_data["pending_channel_title"] = text
        context.user_data["child_state"] = "channel_add_force_link" if state == "channel_add_force_title" else "channel_add_normal_link"
        await update.effective_message.reply_text("Now enter your Telegram channel link.")
        return

    if state in ("channel_add_force_link", "channel_add_normal_link", "channel_add_payment_link"):
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        try:
            channel = await resolve_child_admin_channel(context.bot, text, require_admin=(state != "channel_add_normal_link"))
        except PermissionError as exc:
            await update.effective_message.reply_text(f"⚠️ {exc}")
            return
        except Exception as exc:
            await update.effective_message.reply_text(f"❌ {str(exc)[:250]}")
            return
        kind = "force" if state == "channel_add_force_link" else "normal" if state == "channel_add_normal_link" else "payment"
        if kind in ("force", "normal"):
            channel["title"] = context.user_data.pop("pending_channel_title", None) or channel["title"]
        if kind == "payment":
            # Test an actual post before saving this as the withdrawal destination.
            try:
                await context.bot.send_message(
                    chat_id=int(channel["chat_id"]),
                    text="✅ Payment Channel connected successfully. Withdrawal notifications from this bot will appear here."
                )
            except Exception as exc:
                log.exception("Payment Channel posting test failed for bot %s", record_id)
                await update.effective_message.reply_text(
                    "❌ Telegram did not allow this bot to post in that channel. "
                    "Make sure the bot is an administrator with permission to post messages, then add it again.\n\n"
                    f"Telegram error: {str(exc)[:500]}"
                )
                return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            if kind == "payment":
                channel["title"] = "Payment Channel"
                settings["payment_channel"] = channel
                # Adding a Payment Channel makes the Auto Approve setting
                # available to the owner; preserve its current ON/OFF choice.
            else:
                key = "force_join_channels" if kind == "force" else "normal_channels"
                entries = list(settings.get(key, []) or [])
                if any(int(item.get("chat_id", 0)) == int(channel["chat_id"]) for item in entries):
                    await update.effective_message.reply_text("That channel is already in the list.")
                    return
                entries.append(channel)
                settings[key] = entries
            config.settings = settings
            db.session.commit()
        context.user_data.pop("child_state", None)
        label = "Withdrawal Account" if kind == "payment" else "Force-join channel" if kind == "force" else "Normal channel"
        if kind == "payment" and context.user_data.pop("return_to_withdrawal_settings", False):
            await update.effective_message.reply_text(f"✅ {label} set successfully.")
            await show_withdrawal_settings(update.effective_message, context)
        else:
            await update.effective_message.reply_text(f"✅ {label} added successfully.", reply_markup=child_channel_settings_markup(record_id, owner_id))
        return

    if state == "channel_add_whatsapp_link":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        link = text.strip()
        if not re.match(r"^https?://", link, re.I) or len(link) > 500:
            await update.effective_message.reply_text("Enter a valid WhatsApp channel link beginning with https://.")
            return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            entries = list(settings.get("whatsapp_channels", []) or [])
            if not any(item.get("link") == link for item in entries):
                entries.append({"title": "WhatsApp Channel", "link": link})
            settings["whatsapp_channels"] = entries
            config.settings = settings
            db.session.commit()
        context.user_data.pop("child_state", None)
        await update.effective_message.reply_text("✅ WhatsApp channel added successfully.", reply_markup=child_channel_settings_markup(record_id, owner_id))
        return

    if state == "channel_add_whatsapp_count":
        if not child_admin_allowed(context, uid, child_admin_permission_for_state(state)):
            context.user_data.pop("child_state", None)
            return
        try:
            count = int(text)
            if not 1 <= count <= 20:
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text("Enter a whole number from 1 to 20.")
            return
        with flask_app.app_context():
            config = BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config:
                config = BotConfiguration(bot_id=record_id, settings={})
                db.session.add(config)
            settings = dict(config.settings or {})
            settings["whatsapp_appearance_count"] = count
            config.settings = settings
            db.session.commit()
        context.user_data.pop("child_state", None)
        await update.effective_message.reply_text(f"✅ WhatsApp appearance count set to {count}.", reply_markup=child_channel_settings_markup(record_id, owner_id))
        return

    if not text and not (state and state.startswith("withdrawal_photo_") and update.effective_message.photo):
        return

    menu_labels = {"👤 Account", "👥 Invite", "📋 Tasks", "🎁 Bonus", "🎟 Gift Code", "💸 Withdraw", "💬 Support", "📊 Statistics"}
    if text in menu_labels:
        context.user_data.pop("child_state", None)
        context.user_data.pop("withdraw_account_pending", None)
        context.user_data.pop("withdraw_preview", None)
        context.user_data.pop("withdraw_account", None)
    state = context.user_data.get("child_state")

    if state and state.startswith("withdrawal_photo_"):
        if uid!=owner_id: context.user_data.pop("child_state",None); return
        if not update.effective_message.photo:
            await update.effective_message.reply_text("Please send a photo image."); return
        status=state.replace("withdrawal_photo_","")
        if status not in ("pending","paid","rejected"):
            context.user_data.pop("child_state",None); return
        with flask_app.app_context():
            owner=User.query.filter_by(telegram_id=uid).first()
            if status!="pending" and not (owner and owner.is_premium):
                context.user_data.pop("child_state",None)
                await update.effective_message.reply_text("Paid and Rejected photos are Premium features."); return
            config=BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config=BotConfiguration(bot_id=record_id,settings={}); db.session.add(config)
            values=dict(config.settings or {}); values["withdrawal_photo_"+status]=update.effective_message.photo[-1].file_id
            config.settings=values; db.session.commit()
        context.user_data.pop("child_state",None)
        await update.effective_message.reply_text("✅ "+status.title()+" withdrawal photo saved.")
        await show_withdrawal_settings(update.effective_message,context); return

    if state and state.startswith("withdrawal_daily_limit_"):
        if uid!=owner_id: context.user_data.pop("child_state",None); return
        kind=state.rsplit("_",1)[1]
        try:
            value=float(text.replace(",","").replace("₦","").strip()) if kind=="amount" else int(text)
            if value<0 or value>=1000000000000: raise ValueError()
        except (TypeError,ValueError):
            await update.effective_message.reply_text("Enter a valid limit (0 or greater). Set 0 to disable this daily limit."); return
        with flask_app.app_context():
            config=BotConfiguration.query.filter_by(bot_id=record_id).first()
            if not config: config=BotConfiguration(bot_id=record_id,settings={}); db.session.add(config)
            values=dict(config.settings or {})
            if kind=="amount":
                values["daily_withdrawal_amount_limit"]=value
                values.pop("daily_withdrawal_count_limit",None)
            else:
                values["daily_withdrawal_count_limit"]=value
                values.pop("daily_withdrawal_amount_limit",None)
            config.settings=values; db.session.commit()
        context.user_data.pop("child_state",None)
        await update.effective_message.reply_text("✅ Daily withdrawal limit saved.")
        await show_withdrawal_settings(update.effective_message,context); return

    if state == "withdraw_account":
        if len(text) > 300:
            await update.effective_message.reply_text("Enter a valid withdrawal account (maximum 300 characters).")
            return
        context.user_data["withdraw_account_pending"] = text
        await update.effective_message.reply_text(
            f"Would you like us to save this account?\n\n{text}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Yes", callback_data="user:withdraw:yes"),
                InlineKeyboardButton("No", callback_data="user:withdraw:no")
            ]])
        )
        return

    if state == "withdraw_amount":
        try:
            if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", text.strip()):
                raise ValueError()
            amount = round(float(text.strip()), 2)
            if amount <= 0:
                raise ValueError()
        except ValueError:
            await update.effective_message.reply_text(f"Enter a valid withdrawal amount in {CHILD_CURRENCY_NAME.get()} greater than zero (numbers only).")
            return
        with flask_app.app_context():
            settings = child_settings(record_id)
            minimum = settings.get("minimum_withdrawal", settings.get("min_withdrawal", 0))
            maximum = settings.get("maximum_withdrawal", settings.get("max_withdrawal", 0))
            fixed_fee = max(0, float(settings.get("withdrawal_fee", 0) or 0))
            percentage = max(0, min(100, float(settings.get("withdrawal_percentage", 0) or 0)))
            fee = round(amount * percentage / 100, 2) if percentage else fixed_fee
            fee_description = f"{percentage:g}%" if percentage else "Fixed fee"
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            balance = float(user.balance or 0) if user else 0
        if minimum in (None, "", 0, "0") or maximum in (None, "", 0, "0") or float(minimum or 0) <= 0 or float(maximum or 0) <= 0:
            context.user_data.pop("child_state", None)
            context.user_data.pop("withdraw_account", None)
            await update.effective_message.reply_text(
                "⚠️ Withdrawal is currently unavailable because the admin has not set the minimum and maximum withdrawal amounts.",
                reply_markup=child_user_keyboard()
            )
            return
        minimum, maximum = float(minimum), float(maximum)
        if amount < minimum:
            await update.effective_message.reply_text(f"Minimum withdrawal is {child_money(minimum)}. Enter a valid amount.")
            return
        if amount > maximum:
            await update.effective_message.reply_text(f"Maximum withdrawal is {child_money(maximum)}. Enter a valid amount.")
            return
        if amount > balance:
            await update.effective_message.reply_text(f"Insufficient balance. Available: {child_money(balance)}.")
            return
        with flask_app.app_context():
            daily_amount_limit=child_settings(record_id).get("daily_withdrawal_amount_limit")
            daily_count_limit=child_settings(record_id).get("daily_withdrawal_count_limit")
            daily_rows=BotWithdrawal.query.filter(
                BotWithdrawal.bot_id==record_id, BotWithdrawal.bot_user_id==user.id,
                db.func.date(BotWithdrawal.created_at)==utcnow().date()).all()
            daily_total=sum(float(item.amount or 0) for item in daily_rows)
        if daily_count_limit and len(daily_rows)>=int(daily_count_limit):
            await update.effective_message.reply_text("You have reached your daily withdrawal count limit."); return
        if daily_amount_limit and daily_total+amount>float(daily_amount_limit):
            await update.effective_message.reply_text(f"Daily withdrawal amount limit: {child_money(daily_amount_limit)}. Already requested today: {child_money(daily_total)}."); return
        account = context.user_data.get("withdraw_account")
        if not account:
            context.user_data["child_state"] = "withdraw_account"
            await update.effective_message.reply_text("Enter your withdrawal account first.")
            return
        context.user_data["withdraw_preview"] = {
            "amount": amount, "fee": fee, "net": max(0, amount - fee), "account": account
        }
        await update.effective_message.reply_text(
            "🧾 WITHDRAWAL PREVIEW\n\n"
            f"Withdrawal amount: {child_money(amount)}\n"
            f"Fee ({fee_description}): {child_money(fee)}\n"
            f"Amount you will receive: {child_money(max(0, amount-fee))}\n"
            f"Withdrawal account: {account}\n\nConfirm or decline this request.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm", callback_data="user:withdraw:confirm"),
                InlineKeyboardButton("❌ Decline", callback_data="user:withdraw:decline")
            ]])
        )
        return

    if state == "support_reply":
        if uid != child_admin_id(context):
            context.user_data.pop("child_state", None)
            context.user_data.pop("support_reply_user_id", None)
            return
        target_id = context.user_data.pop("support_reply_user_id", None)
        context.user_data.pop("child_state", None)
        if not target_id:
            await update.effective_message.reply_text("This support reply session has expired.")
            return
        try:
            await context.bot.send_message(
                chat_id=int(target_id),
                text=f"💬 SUPPORT REPLY\n\n{text}"
            )
            await update.effective_message.reply_text("✅ Your reply has been sent to the user.")
        except Exception:
            log.exception("Could not deliver support reply to user %s", target_id)
            await update.effective_message.reply_text("❌ Reply could not be delivered. The user may have blocked this bot.")
        return

    if state == "support":
        context.user_data.pop("child_state", None)
        try:
            await context.bot.send_message(
                child_admin_id(context),
                f"💬 SUPPORT MESSAGE\n\nBot: @{context.application.bot.username}\n"
                f"From: {update.effective_user.full_name} ({uid})\n\n{text}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("↩️ Reply to User", callback_data=f"support:reply:{uid}")
                ]])
            )
            await update.effective_message.reply_text("✅ Your support message has been sent.", reply_markup=child_user_keyboard())
        except Exception:
            log.exception("Could not forward created-bot support message")
            await update.effective_message.reply_text("❌ Your message could not be delivered.", reply_markup=child_user_keyboard())
        return
    if state == "gift_code":
        code_text = text.strip().upper()
        context.user_data.pop("child_state", None)
        try:
            with flask_app.app_context():
                user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
                gift = GiftCode.query.filter_by(bot_id=record_id).filter(db.func.upper(GiftCode.code) == code_text).with_for_update().first()
                if not user or not gift:
                    raise ValueError("This gift code is invalid.")
                existing = GiftCodeRedemption.query.filter_by(
                    gift_code_id=gift.id, telegram_id=uid
                ).first()
                if existing:
                    raise ValueError("You have already used this gift code.")
                used = GiftCodeRedemption.query.filter_by(gift_code_id=gift.id, bot_id=record_id).count()
                if used >= int(gift.max_uses):
                    raise ValueError("This gift code has reached its usage limit.")
                user.balance = (user.balance or 0) + gift.amount
                db.session.add(GiftCodeRedemption(
                    gift_code_id=gift.id, bot_user_id=user.id, bot_id=record_id, telegram_id=uid
                ))
                reward = gift.amount
                db.session.commit()
            await update.effective_message.reply_text(
                f"🎉 GIFT CODE REDEEMED\n\nCode: {code_text}\nAmount added: {child_money(reward)}",
                reply_markup=child_user_keyboard()
            )
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}", reply_markup=child_user_keyboard())
        except Exception:
            with flask_app.app_context():
                db.session.rollback()
            log.exception("Gift code redemption failed for bot %s user %s", record_id, uid)
            await update.effective_message.reply_text("❌ The gift code could not be redeemed right now. Please try again.", reply_markup=child_user_keyboard())
        return

    if text == "👤 Account":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            balance = child_money(user.balance if user else 0)
            invite_count = BotUser.query.filter_by(bot_id=record_id, referred_by=user.id).count() if user else 0
            withdrawn_total = db.session.query(
                db.func.coalesce(db.func.sum(BotWithdrawal.amount), 0)
            ).filter_by(bot_id=record_id, bot_user_id=user.id).scalar() if user else 0
        invite_link = f"https://t.me/{context.application.bot.username}?start=ref_{uid}"
        await update.effective_message.reply_text(
            f"👤 MY ACCOUNT\n\n"
            f"Name: {update.effective_user.full_name}\n"
            f"Username: @{update.effective_user.username or 'Not set'}\n"
            f"Telegram ID: {uid}\n\n"
            f"💰 Balance: {balance}\n"
            f"👥 Total Invites: {invite_count}\n"
            f"💸 Total Withdrawn: {child_money(withdrawn_total)}"
        )
    elif text == "👥 Invite":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            count = BotUser.query.filter_by(bot_id=record_id, referred_by=user.id).count() if user else 0
        link = f"https://t.me/{context.application.bot.username}?start=ref_{uid}"
        await update.effective_message.reply_text(
            "👥 INVITE & EARN\n\n🚀 Invite people using your personal link.\n"
            "Your successful referrals will appear in Invite Statistics.\n\n"
            f"👥 Total Invites: {count}\n\n"
            f"Your Invite Link:\n{link}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("👥 Invite Statistics", callback_data="user:invite_stats")],
                [InlineKeyboardButton("📋 Copy Invite Link", copy_text=CopyTextButton(text=link))]
            ]), disable_web_page_preview=True
        )
    elif text == "📋 Tasks":
        with flask_app.app_context():
            all_tasks = child_all_tasks(child_settings(record_id))
            statuses = {row.task_key: row.status for row in BotTaskCompletion.query.filter_by(bot_id=record_id, telegram_id=uid).all()}
            tasks = [task for task in all_tasks if statuses.get(str(task.get("key"))) != "approved"]
        if not tasks:
            await update.effective_message.reply_text("📋 AVAILABLE TASKS\n\nNo tasks are available right now.", reply_markup=child_user_keyboard())
        else:
            rows = []
            for task in tasks[:30]:
                status = statuses.get(str(task.get("key")))
                suffix = " ⏳" if status == "pending" else ""
                rows.append([InlineKeyboardButton(str(task.get("title", "Task"))[:52] + suffix,
                                                  callback_data=f"user:taskopen:{task.get('key')}")])
            await update.effective_message.reply_text("📋 AVAILABLE TASKS", reply_markup=InlineKeyboardMarkup(rows))
    elif text == "🎁 Bonus":
        with flask_app.app_context():
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            expiry = user.bonus_next_at if user else None
            if expiry and expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        if expiry and expiry > utcnow():
            sent = await update.effective_message.reply_text(
                "🎁 BONUS ALREADY CLAIMED\n\n⏳ You can try again in: " + remaining_label(expiry)
            )
            jobs = context.application.bot_data.setdefault("bonus_countdowns", {})
            old = jobs.pop(uid, None)
            if old:
                old.cancel()
            jobs[uid] = asyncio.create_task(
                child_bonus_countdown(context.bot, sent.chat_id, sent.message_id, expiry)
            )
        else:
            await update.effective_message.reply_text(
                "🎁 DAILY BONUS\n\nClaim once every 24 hours.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Claim Bonus", callback_data="user:bonus")]])
            )
    elif text == "🎟 Gift Code":
        context.user_data["child_state"] = "gift_code"
        await update.effective_message.reply_text("🎟 Enter your gift code.")
    elif text == "💸 Withdraw":
        with flask_app.app_context():
            settings = child_settings(record_id)
            withdrawal_enabled = settings.get("withdrawal_enabled", True) is not False
            payment_channel = settings.get("payment_channel")
            owner = User.query.filter_by(telegram_id=child_admin_id(context)).first()
            owner_is_premium = bool(owner and owner.is_premium)
            if owner_is_premium and not (isinstance(payment_channel, dict) and payment_channel.get("chat_id")):
                config = BotConfiguration.query.filter_by(bot_id=record_id).first()
                if not config:
                    config = BotConfiguration(bot_id=record_id, settings={})
                    db.session.add(config)
                updated_settings = dict(config.settings or {})
                updated_settings["auto_approve_withdrawals"] = True
                updated_settings.pop("approve_withdrawals", None)
                config.settings = updated_settings
                db.session.commit()
                settings = updated_settings
            user = BotUser.query.filter_by(bot_id=record_id, telegram_id=uid).first()
            saved = user.saved_withdrawal_account if user else None
            gate_enabled = bool(settings.get("task_before_withdrawal_enabled"))
            required_tasks = int(settings.get("task_before_withdrawal_count", 0) or 0)
            active_task_keys = [str(task.get("key")) for task in child_all_tasks(settings)]
            approved_tasks = BotTaskCompletion.query.filter(
                BotTaskCompletion.bot_id == record_id,
                BotTaskCompletion.telegram_id == uid,
                BotTaskCompletion.status == "approved",
                BotTaskCompletion.task_key.in_(active_task_keys or ["__no_active_tasks__"])
            ).count()
        if not withdrawal_enabled:
            await update.effective_message.reply_text("💳 Withdrawals are currently turned off by the bot owner.")
            return
        if not payment_channel and not owner_is_premium:
            await update.effective_message.reply_text(
                "⚠️ Withdrawal Unavailable. The bot owner has not set a Payment Channel.",
                reply_markup=child_user_keyboard()
            )
            return
        if gate_enabled and approved_tasks < required_tasks:
            await update.effective_message.reply_text(
                f"📋 TASK REQUIREMENT BEFORE WITHDRAWAL\n\nTask Level: {approved_tasks}/{required_tasks}\n"
                f"Approved Tasks: {approved_tasks} out of {required_tasks}\n\n"
                "Complete and get approval for the required tasks before requesting a withdrawal.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📋 View Tasks", callback_data="user:menu:tasks")]]))
            return
        if saved:
            await update.effective_message.reply_text(
                f"Use your saved withdrawal account?\n\n{saved}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Use saved account", callback_data="user:withdraw:saved"),
                    InlineKeyboardButton("Enter another account", callback_data="user:withdraw:new")
                ]])
            )
        else:
            context.user_data["child_state"] = "withdraw_account"
            await update.effective_message.reply_text("💳 Enter your withdrawal account.")
    elif text == "💬 Support":
        context.user_data["child_state"] = "support"
        await update.effective_message.reply_text("💬 Send your message to the bot owner.")
    elif text == "📊 Statistics":
        with flask_app.app_context():
            total_users = BotUser.query.filter_by(bot_id=record_id).count()
            total_invites = BotUser.query.filter(
                BotUser.bot_id == record_id, BotUser.referred_by.isnot(None)
            ).count()
            total_withdrawn = db.session.query(
                db.func.coalesce(db.func.sum(BotWithdrawal.amount), 0)
            ).filter_by(bot_id=record_id).scalar()
            total_paid = db.session.query(
                db.func.coalesce(db.func.sum(BotWithdrawal.net_amount), 0)
            ).filter(
                BotWithdrawal.bot_id == record_id,
                db.func.lower(BotWithdrawal.status) == "paid"
            ).scalar()
        with flask_app.app_context():
            watermark = child_payment_watermark(child_settings(record_id))
        watermark_line = f"\n\n👤 Created by: {watermark}" if watermark else ""
        await update.effective_message.reply_text(
            f"📊 BOT STATISTICS\n\n"
            f"👥 Total Users: {total_users}\n"
            f"👥 Total Invites: {total_invites}\n"
            f"💸 Total Withdrawn: {child_money(total_withdrawn)}\n"
            f"💰 Total Paid: {child_money(total_paid)}"
            f"{watermark_line}",
            reply_markup=child_user_keyboard()
        )

async def child_channel_security_monitor(bot, record_id):
    """Periodically enforce protected-channel membership for referred users."""
    while True:
        try:
            await asyncio.sleep(45)
            with flask_app.app_context():
                settings = child_settings(record_id)
                if not settings.get("channel_security_enabled"):
                    continue
                invitees = BotUser.query.filter(
                    BotUser.bot_id == record_id, BotUser.referred_by.isnot(None)
                ).all()
                candidates = [
                    (row.id, int(row.telegram_id))
                    for row in invitees
                    if ReferralSecurityRecord.query.filter_by(
                        bot_id=record_id, invitee_id=row.id
                    ).first()
                ]
            for invitee_id, telegram_id in candidates:
                member_ok = await child_security_membership_ok(bot, record_id, telegram_id)
                if member_ok:
                    continue
                with flask_app.app_context():
                    record = ReferralSecurityRecord.query.filter_by(
                        bot_id=record_id, invitee_id=invitee_id
                    ).with_for_update().first()
                    invitee = db.session.get(BotUser, invitee_id)
                    if not record or not invitee:
                        continue
                    should_notify = bool(invitee.channel_verified)
                    if not record.deducted:
                        inviter = db.session.get(BotUser, record.inviter_id)
                        if inviter:
                            inviter.balance = max(0, float(inviter.balance or 0) - float(record.reward_amount or 0))
                        record.deducted = True
                        record.deducted_at = utcnow()
                    invitee.channel_verified = False
                    db.session.commit()
                if not should_notify:
                    continue
                try:
                    await child_join_prompt(
                        SimpleNamespace(reply_text=lambda *args, **kwargs: bot.send_message(
                            chat_id=telegram_id, text=args[0], **kwargs
                        )),
                        "this bot",
                        SimpleNamespace(application=SimpleNamespace(bot_data={
                            "botworld_record_id": record_id
                        })),
                        notice="🔒 CHANNEL SECURITY\n\nYou left a protected channel. Rejoin ALL required channels to restore access."
                    )
                except Exception as exc:
                    log.debug("Could not notify security-blocked user %s: %s", telegram_id, str(exc)[:140])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Channel Security monitor failed for bot %s", record_id)


def is_revoked_bot_token_error(exc):
    """Return True only for Telegram authentication failures, not transient polling errors."""
    if isinstance(exc, (InvalidToken, Forbidden)):
        return True
    message = str(exc or "").lower()
    return (
        "401 unauthorized" in message
        or "unauthorized: the bot token is invalid" in message
        or "invalid bot token" in message
    )


async def disconnect_created_bot(record_id: int, reason="token revoked"):
    """Disconnect one revoked/deleted child bot without affecting BOT WORLD or other bots."""
    record_id = int(record_id)
    owner_telegram_id = None
    bot_label = "Your bot"
    with flask_app.app_context():
        record = db.session.get(CreatedBot, record_id)
        if not record or record.deleted:
            return
        owner = db.session.get(User, record.owner_id)
        owner_telegram_id = int(owner.telegram_id) if owner else None
        bot_label = f"{record.name or 'Bot'} (@{record.username})" if record.username else str(record.name or "Bot")
        record.active = False
        record.deleted = True
        db.session.commit()

    # Remove only this child from the in-memory registry.
    async with MANAGED_BOTS_LOCK:
        child = MANAGED_BOTS.pop(record_id, None)

    if child:
        security_task = child.bot_data.get("channel_security_task")
        if security_task:
            security_task.cancel()
        try:
            if child.updater and child.updater.running:
                await child.updater.stop()
        except Exception:
            log.debug("Revoked bot updater already stopped: record=%s", record_id, exc_info=True)
        try:
            if child.running:
                await child.stop()
        except Exception:
            log.debug("Revoked bot application already stopped: record=%s", record_id, exc_info=True)
        try:
            await child.shutdown()
        except Exception:
            log.debug("Revoked bot shutdown cleanup failed: record=%s", record_id, exc_info=True)

    if owner_telegram_id and TOKEN:
        notice = (
            "⚠️ BOT DISCONNECTED\n\n"
            f"{bot_label} has been disconnected from My Bots.\n\n"
            "The BotFather link/token was revoked, or the bot was deleted through BotFather. "
            "If you still want to use it, create or restore the bot in BotFather and connect it again.\n\n"
            "Your BOT WORLD account and other connected bots are not affected."
        )
        try:
            await asyncio.to_thread(
                telegram_request, "sendMessage", TOKEN,
                {"chat_id": owner_telegram_id, "text": notice}
            )
        except Exception as exc:
            log.warning("Could not notify owner %s about disconnected bot %s: %s",
                        owner_telegram_id, record_id, str(exc)[:180])
    log.warning("Disconnected revoked child bot only: record=%s reason=%s", record_id, str(reason)[:160])


def child_polling_error_callback(record_id: int, exc):
    """PTB polling callback: schedule cleanup only for revoked/deleted bot tokens."""
    if not is_revoked_bot_token_error(exc):
        log.warning("Created bot polling error (will retry normally): record=%s error=%s",
                    record_id, str(exc)[:180])
        return
    try:
        asyncio.get_running_loop().create_task(
            disconnect_created_bot(record_id, reason=str(exc))
        )
    except RuntimeError:
        log.exception("Could not schedule revoked-bot cleanup: record=%s", record_id)


async def start_managed_bot(record_id: int):
    """Start one saved bot and return only after its polling loop is running."""
    async with MANAGED_BOTS_LOCK:
        existing = MANAGED_BOTS.get(int(record_id))
        if existing:
            updater = existing.updater
            if updater and updater.running:
                return existing

        with flask_app.app_context():
            record = db.session.get(CreatedBot, int(record_id))
            if not record or record.deleted or not record.active:
                raise RuntimeError("This bot is marked inactive or no longer exists.")
            token = decrypt_token(record.encrypted_token)
            owner = db.session.get(User, record.owner_id)
            if not owner:
                raise RuntimeError("The bot owner account could not be found.")
            bot_name = record.name
            owner_telegram_id = int(owner.telegram_id)

        child = Application.builder().token(token).build()
        child.bot_data["botworld_record_id"] = int(record_id)
        child.bot_data["botworld_name"] = bot_name
        child.bot_data["botworld_owner_id"] = owner_telegram_id
        child.add_handler(CommandHandler("start", managed_bot_start_command))
        child.add_handler(CommandHandler("admin", managed_bot_admin_command))
        child.add_handler(CallbackQueryHandler(child_join_callback, pattern=r"^join:"))
        child.add_handler(CallbackQueryHandler(child_user_callback, pattern=r"^user:"))
        child.add_handler(CallbackQueryHandler(child_support_callback, pattern=r"^support:"))
        child.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, child_user_text))

        initialized = False
        started = False
        try:
            await child.initialize()
            initialized = True
            await child.start()
            started = True
            if not child.updater:
                raise RuntimeError("Telegram polling is unavailable for this bot.")
            await child.updater.start_polling(
                drop_pending_updates=False,
                allowed_updates=Update.ALL_TYPES,
                error_callback=lambda exc: child_polling_error_callback(int(record_id), exc)
            )
            child.bot_data["channel_security_task"] = asyncio.create_task(
                child_channel_security_monitor(child.bot, int(record_id))
            )
            MANAGED_BOTS[int(record_id)] = child
            log.info("Created bot is online: record=%s name=%s", record_id, bot_name)
            return child
        except Exception:
            log.exception("Could not start created bot: record=%s", record_id)
            if child.updater and child.updater.running:
                try:
                    await child.updater.stop()
                except Exception:
                    log.exception("Could not stop failed bot updater: record=%s", record_id)
            if started:
                try:
                    await child.stop()
                except Exception:
                    log.exception("Could not stop failed bot application: record=%s", record_id)
            if initialized:
                try:
                    await child.shutdown()
                except Exception:
                    log.exception("Could not shut down failed bot application: record=%s", record_id)
            raise


async def support_reminder_monitor(application: Application):
    """Repeat active, unseen support requests every ten minutes until Seen."""
    last_sent = {}
    while True:
        try:
            await asyncio.sleep(60)
            with flask_app.app_context():
                pending = InboxMessage.query.filter_by(
                    category="support", status="active"
                ).order_by(InboxMessage.created_at.asc()).all()
                snapshots = []
                for item in pending:
                    support = SupportMessage.query.filter_by(
                        user_id=item.user_id, message=item.message
                    ).order_by(SupportMessage.created_at.desc()).first()
                    if not support or support.is_read:
                        last_sent.pop(item.id, None)
                        continue
                    user = db.session.get(User, item.user_id)
                    if user:
                        snapshots.append({
                            "id": item.id, "message": item.message,
                            "name": user.first_name or "User",
                            "username": user.username or "Not set",
                            "special_id": user.special_id,
                            "telegram_id": int(user.telegram_id)
                        })
            now = utcnow()
            for row in snapshots:
                if row["id"] not in last_sent:
                    last_sent[row["id"]] = now
                    continue
                if (now - last_sent[row["id"]]).total_seconds() < 600:
                    continue
                markup = InlineKeyboardMarkup([[
                    InlineKeyboardButton("👁 Seen", callback_data=f"inbox:seen:{row['id']}")
                ]])
                await application.bot.send_message(
                    chat_id=int(OWNER_ID),
                    text=(
                        "🔔 REMINDER — REVIEW NEEDED\n\n"
                        f"From: {row['name']}\nUsername: @{row['username']}\n"
                        f"Special ID: {row['special_id']}\nTelegram ID: {row['telegram_id']}\n\n"
                        f"{row['message']}"
                    )[:4000],
                    reply_markup=markup
                )
                last_sent[row["id"]] = now
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Support reminder monitor encountered an error")


async def start_all_created_bots(application: Application):
    """Reconcile Premium expiry before restoring connected bots after a restart."""
    apply_premium_expiry_resets()
    with flask_app.app_context():
        record_ids = [
            row.id for row in CreatedBot.query.filter_by(active=True, deleted=False)
            .order_by(CreatedBot.id.asc()).all()
        ]
    for record_id in record_ids:
        try:
            child = await start_managed_bot(record_id)
            await notify_premium_expiry_to_bot_users(record_id, child)
        except Exception as exc:
            if is_revoked_bot_token_error(exc):
                await disconnect_created_bot(record_id, reason=str(exc))
            else:
                log.error("Saved bot %s could not be restored: %s", record_id, str(exc)[:240])
    application.bot_data["premium_expiry_monitor"] = asyncio.create_task(
        premium_expiry_monitor(application)
    )
    application.bot_data["support_reminder_monitor"] = asyncio.create_task(
        support_reminder_monitor(application)
    )


async def stop_all_created_bots(application: Application):
    """Stop child polling applications cleanly during a process shutdown."""
    support_task = application.bot_data.pop("support_reminder_monitor", None)
    if support_task:
        support_task.cancel()
        try:
            await support_task
        except asyncio.CancelledError:
            pass
    lifecycle_task = application.bot_data.pop("premium_expiry_monitor", None)
    if lifecycle_task:
        lifecycle_task.cancel()
        try:
            await lifecycle_task
        except asyncio.CancelledError:
            pass
    async with MANAGED_BOTS_LOCK:
        running = list(MANAGED_BOTS.items())
        MANAGED_BOTS.clear()
    for record_id, child in running:
        try:
            security_task = child.bot_data.get("channel_security_task")
            if security_task:
                security_task.cancel()
                try:
                    await security_task
                except asyncio.CancelledError:
                    pass
            if child.updater and child.updater.running:
                await child.updater.stop()
            if child.running:
                await child.stop()
            await child.shutdown()
            log.info("Stopped created bot runtime: record=%s", record_id)
        except Exception:
            log.exception("Error while stopping created bot runtime: record=%s", record_id)


def main():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is required to run the BOT WORLD Creator Bot.")
    application = Application.builder().token(TOKEN).post_init(start_all_created_bots).post_shutdown(stop_all_created_bots).build()
    # Run ban enforcement before every command, text message, and callback.
    application.add_handler(TypeHandler(Update, enforce_ban_for_every_update), group=-1)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("inbox", inbox_command))
    application.add_handler(CommandHandler("cancel", lambda update, context: cancel_command(update, context)))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Starting BOT WORLD Creator Bot polling.")
    application.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)

async def cancel_command(update, context):
    if update.effective_user and not is_owner(update.effective_user.id):
        with flask_app.app_context():
            user = User.query.filter_by(telegram_id=update.effective_user.id).first()
            if user and user.banned:
                clear_flow(context)
                await send_banned_notice(update.effective_message, user.ban_reason)
                return
    clear_flow(context)
    await update.effective_message.reply_text("Session closed.", reply_markup=admin_kb() if is_owner(update.effective_user.id) else main_kb())

if __name__ == "__main__":
    main()
