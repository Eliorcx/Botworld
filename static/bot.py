import os
import logging
from datetime import datetime, timezone

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

from app import (
    app,
    db,
    User,
    CreatedBot,
    OWNER_ID,
    MINI_APP_URL,
    SUPPORT_USERNAME,
    generate_special_id,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()


def main_menu():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👤 My Account", callback_data="account"),
            InlineKeyboardButton("🤖 Create Bot", callback_data="create"),
        ],
        [
            InlineKeyboardButton("📂 My Bots", callback_data="mybots"),
            InlineKeyboardButton("💎 Premium", callback_data="premium"),
        ],
        [
            InlineKeyboardButton("📊 Statistics", callback_data="stats"),
            InlineKeyboardButton("📢 Promotion", callback_data="promotion"),
        ],
        [
            InlineKeyboardButton("💬 Support", callback_data="support"),
        ],
    ])


def mini_app_button():
    if MINI_APP_URL:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "🚀 Open Botworld Mini App",
                web_app=WebAppInfo(url=MINI_APP_URL)
            )
        ]])

    return None


def get_or_create_user(telegram_user):
    user = User.query.filter_by(
        telegram_id=telegram_user.id
    ).first()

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
    if not user.premium_until:
        return False

    expiry = user.premium_until
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    return expiry > datetime.now(timezone.utc)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with app.app_context():
        user = get_or_create_user(update.effective_user)

        await update.message.reply_text(
            f"👋 Welcome to Botworld, {user.first_name}!\n\n"
            "Create and manage your own Telegram bots.\n\n"
            "Choose an option below:",
            reply_markup=main_menu(),
        )


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    telegram_id = str(update.effective_user.id)

    if telegram_id == OWNER_ID:
        await update.message.reply_text(
            "👑 Owner Admin Panel\n\n"
            "Open the Mini App to manage Botworld.",
            reply_markup=mini_app_button(),
        )
        return

    with app.app_context():
        user = User.query.filter_by(
            telegram_id=update.effective_user.id
        ).first()

        if user and is_premium(user):
            await update.message.reply_text(
                "💎 Your Premium Admin Panel is available in the Mini App.",
                reply_markup=mini_app_button(),
            )
        else:
            await update.message.reply_text(
                "Your bot's Admin Panel is opened inside the bot you created.\n\n"
                "Open your created bot and send /admin."
            )


async def menu_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()

    with app.app_context():
        user = get_or_create_user(query.from_user)

        if query.data == "account":
            await query.edit_message_text(
                "👤 MY ACCOUNT\n\n"
                f"Name: {user.first_name}\n"
                f"Username: @{user.username if user.username else 'Not set'}\n"
                f"Botworld ID: {user.special_id}\n"
                f"Premium: {'Active' if is_premium(user) else 'Inactive'}",
                reply_markup=main_menu(),
            )

        elif query.data == "create":
            await query.edit_message_text(
                "🤖 CREATE BOT\n\n"
                "Open the Botworld Mini App to begin creating your bot.\n\n"
                "Describe what your bot should do. You can provide its "
                "BotFather token securely inside the Mini App.",
                reply_markup=mini_app_button(),
            )

        elif query.data == "mybots":
            bots = CreatedBot.query.filter_by(
                owner_id=user.id,
                deleted=False
            ).order_by(CreatedBot.created_at.desc()).all()

            if not bots:
                message = "📂 You have not connected any bots yet."
            else:
                message = "📂 YOUR BOTS\n\n"
                for bot in bots:
                    state = "🟢 Active" if bot.active else "🔴 Off"
                    message += f"• {bot.name} (@{bot.username}) — {state}\n"

            await query.edit_message_text(
                message,
                reply_markup=mini_app_button(),
            )

        elif query.data == "premium":
            await query.edit_message_text(
                "💎 WELCOME TO BOTWORLD PREMIUM\n\n"
                "Unlock Premium features and manage your bots "
                "through the Botworld Mini App.\n\n"
                f"To activate Premium, kindly contact @{SUPPORT_USERNAME}.",
                reply_markup=main_menu(),
            )

        elif query.data == "stats":
            total = CreatedBot.query.filter_by(
                owner_id=user.id,
                deleted=False
            ).count()

            active = CreatedBot.query.filter_by(
                owner_id=user.id,
                deleted=False,
                active=True
            ).count()

            await query.edit_message_text(
                "📊 YOUR STATISTICS\n\n"
                f"Total bots: {total}\n"
                f"Active bots: {active}\n"
                f"Premium: {'Active' if is_premium(user) else 'Inactive'}",
                reply_markup=main_menu(),
            )

        elif query.data == "promotion":
            await query.edit_message_text(
                "📢 BOTWORLD PROMOTION\n\n"
                "Share Botworld with your friends and invite them "
                "to create their own Telegram bots.",
                reply_markup=main_menu(),
            )

        elif query.data == "support":
            await query.edit_message_text(
                "💬 BOTWORLD SUPPORT\n\n"
                "Contact our support team:\n"
                f"@{SUPPORT_USERNAME}",
                reply_markup=main_menu(),
            )


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "You are back at the main menu.",
        reply_markup=main_menu(),
    )


def run():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")

    application = ApplicationBuilder().token(TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(CallbackQueryHandler(menu_callback))

    application.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    run()
