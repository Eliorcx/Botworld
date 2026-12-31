import os
import logging
from datetime import datetime, timezone

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
)
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    ContextTypes, MessageHandler, filters
)

from app import (
    app, db, User, CreatedBot, AppSetting, OWNER_ID,
    MINI_APP_URL, SUPPORT_USERNAME, generate_special_id,
    encrypt_token, telegram_request, BotConfiguration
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


async def show_main_menu(message, user):
    await message.reply_text(
        f"👋 Welcome to BOT WORLD, {user.first_name}!\n\n"
        "Create and manage your own Telegram bots. Choose an option:",
        reply_markup=main_menu(),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with app.app_context():
        user = get_or_create_user(update.effective_user)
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
        await show_main_menu(update.message, user)


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    telegram_id = str(update.effective_user.id)
    if telegram_id == OWNER_ID:
        markup = mini_app_button()
        await update.message.reply_text(
            "👑 BOT WORLD PLATFORM OWNER PANEL\n\n"
            "Owner-only Mini App testing access.",
            reply_markup=markup,
        )
        return
    await update.message.reply_text(
        "The admin panel for your created bot is opened inside that bot.\n\n"
        "Open your own created bot and send /admin."
    )


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    with app.app_context():
        user = get_or_create_user(query.from_user)
        if query.data == "verify_channels":
            if not await membership_ok(context, query.from_user.id):
                await query.edit_message_text(
                    "Kindly join all channels first, then tap I've Joined.",
                    reply_markup=channel_keyboard(),
                )
                return
            await query.edit_message_text(
                f"👋 Welcome to BOT WORLD, {user.first_name}!\n\n"
                "Choose an option below:",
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
                f"Special User ID: {user.special_id}\n"
                f"Telegram ID: {user.telegram_id}\n"
                f"Active Bots: {active}\n"
                f"Deleted Bots: {deleted}\n"
                f"Account Plan: {plan}\n"
                f"Premium Expiry: {expiry_text}",
            )
        elif query.data == "create":
            await query.edit_message_text(
                "🤖 CREATE BOT\n\n"
                "1. Open @BotFather and create your Telegram bot.\n"
                "2. Copy the API token BotFather gives you.\n"
                "3. Tap Connect Your Bot Token and send the token here.\n\n"
                "Free accounts can have up to 6 active bots. Premium accounts have no platform limit.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🤖 Open @BotFather", url="https://t.me/BotFather")],
                    [InlineKeyboardButton("🔐 Connect Your Bot Token", callback_data="connect_token")],
                    [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")],
                ]),
            )
        elif query.data == "connect_token":
            context.user_data["awaiting_bot_token"] = True
            await query.message.reply_text(
                "🔐 Send your BotFather API token in this private chat. "
                "It will be validated and stored encrypted. Never send it in a group."
            )
        elif query.data == "mybots":
            bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).order_by(CreatedBot.created_at.desc()).all()
            if not bots:
                text = "📂 You have not connected any bots yet."
            else:
                text = "📂 YOUR BOTS\n\n" + "\n\n".join(
                    f"{b.name} (@{b.username})\nStatus: {'Active' if b.active else 'Stopped'}"
                    for b in bots
                )
            await query.edit_message_text(text, reply_markup=main_menu())
        elif query.data == "premium":
            await query.edit_message_text(
                "⭐ BOT WORLD PREMIUM\n\n"
                "• Unlimited bot creation\n"
                "• No watermark\n"
                "• Customizable statistics\n"
                "• No channel restrictions\n"
                "• More premium features\n\n"
                "Contact the platform owner for activation.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("💎 Get Premium Now", url="https://t.me/Elior_plus")
                ], [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")]),
            )
        elif query.data == "stats":
            total = CreatedBot.query.filter_by(owner_id=user.id, deleted=False).count()
            active = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
            await query.edit_message_text(
                "📊 YOUR STATISTICS\n\n"
                f"Total Bots: {total}\nActive Bots: {active}\n"
                f"Account Plan: {'Premium' if is_premium(user) else 'Free'}",
                reply_markup=main_menu(),
            )
        elif query.data == "support":
            await query.edit_message_text(
                "💬 SUPPORT\n\n"
                "Send your support message through the BOT WORLD Mini App, "
                "or contact the support owner.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Contact Support", url=f"https://t.me/{SUPPORT_USERNAME}")
                ], [InlineKeyboardButton("⬅️ Main Menu", callback_data="home")]),
            )
        elif query.data == "promotion":
            await query.edit_message_text("📢 PROMOTION\n\nComing Soon!", reply_markup=main_menu())
        elif query.data == "home":
            await query.edit_message_text("BOT WORLD MAIN MENU", reply_markup=main_menu())


async def receive_bot_token(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
                await update.message.reply_text(
                    "This bot is already connected to a BOT WORLD account. "
                    "If you believe this is an error, contact support."
                )
                return
            active_count = CreatedBot.query.filter_by(
                owner_id=user.id, deleted=False, active=True
            ).count()
            if not is_premium(user) and active_count >= 6:
                await update.message.reply_text(
                    "Your Free plan allows up to 6 active bots. "
                    "Contact @Elior_plus for Premium information."
                )
                return
            created = CreatedBot(
                bot_id=bot_id,
                name=details.get("first_name", "Telegram Bot"),
                username=details["username"],
                encrypted_token=encrypt_token(token),
                owner_id=user.id,
                active=True,
                deleted=False,
            )
            db.session.add(created)
            db.session.flush()
            db.session.add(BotConfiguration(bot_id=created.id, settings={}))
            db.session.commit()
        await update.message.reply_text(
            "✅ Bot Connected Successfully!\n\n"
            f"Bot Name: {details.get('first_name', 'Telegram Bot')}\n"
            f"Bot Username: @{details['username']}\n"
            f"Connection Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n"
            "Status: Token validated and stored. Runtime activation is not yet configured.\n\n"
            "Your token has been stored securely."
        )
    except Exception:
        logging.warning("Bot token connection failed for Telegram user %s; sensitive details suppressed.", update.effective_user.id)
        await update.message.reply_text(
            "I couldn't validate or connect that token. Please check it and try again. "
            "The token was not saved."
        )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_bot_token"] = False
    await update.message.reply_text("You are back at the main menu.", reply_markup=main_menu())


def run():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")
    application = ApplicationBuilder().token(TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(menu_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_bot_token))
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    run()
