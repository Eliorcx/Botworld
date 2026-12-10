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
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

from app import app, db, User, generate_special_id

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

logger = logging.getLogger("Botworld")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_TELEGRAM_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "Elior_plus")


def get_or_create_user(telegram_user):
    with app.app_context():
        user = User.query.filter_by(
            telegram_id=telegram_user.id
        ).first()

        if user:
            user.username = telegram_user.username
            user.first_name = telegram_user.first_name
            db.session.commit()
            return user.special_id

        user = User(
            telegram_id=telegram_user.id,
            special_id=generate_special_id(),
            username=telegram_user.username,
            first_name=telegram_user.first_name,
        )

        db.session.add(user)
        db.session.commit()

        return user.special_id


def main_menu():
    keyboard = [
        [
            InlineKeyboardButton(
                "🤖 Create Bot",
                callback_data="create_bot",
            ),
            InlineKeyboardButton(
                "📂 My Bots",
                callback_data="my_bots",
            ),
        ],
        [
            InlineKeyboardButton(
                "👤 My Account",
                callback_data="account",
            ),
            InlineKeyboardButton(
                "⭐ Premium",
                callback_data="premium",
            ),
        ],
        [
            InlineKeyboardButton(
                "📊 Statistics",
                callback_data="statistics",
            ),
            InlineKeyboardButton(
                "📢 Promotion",
                callback_data="promotion",
            ),
        ],
        [
            InlineKeyboardButton(
                "💬 Support",
                url=f"https://t.me/{SUPPORT_USERNAME}",
            )
        ],
    ]

    return InlineKeyboardMarkup(keyboard)


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    telegram_user = update.effective_user

    if not telegram_user:
        return

    special_id = get_or_create_user(telegram_user)

    text = (
        "🌍 WELCOME TO BOTWORLD!\n\n"
        "Create, manage and explore your own Telegram bots.\n\n"
        f"🆔 Your Botworld ID: {special_id}\n\n"
        "Choose an option below to continue."
    )

    keyboard = []

    if MINI_APP_URL:
        keyboard.append([
            InlineKeyboardButton(
                "🚀 Open Botworld Mini App",
                web_app=WebAppInfo(url=MINI_APP_URL),
            )
        ])

    keyboard.extend(main_menu().inline_keyboard)

    await update.effective_message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def admin(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    telegram_user = update.effective_user

    if not telegram_user:
        return

    if not OWNER_TELEGRAM_ID:
        await update.effective_message.reply_text(
            "Owner administration is not configured."
        )
        return

    if str(telegram_user.id) == OWNER_TELEGRAM_ID:
        if MINI_APP_URL:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "Open Owner Admin Panel",
                    web_app=WebAppInfo(url=MINI_APP_URL),
                )
            ]])

            await update.effective_message.reply_text(
                "👑 Welcome to Botworld Owner Administration.",
                reply_markup=keyboard,
            )
        else:
            await update.effective_message.reply_text(
                "The Mini App URL has not been configured."
            )

        return

    await update.effective_message.reply_text(
        "Use /admin inside your created bot to access its administration panel."
    )


async def button_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    query = update.callback_query
    await query.answer()

    telegram_user = query.from_user

    if query.data == "account":
        with app.app_context():
            user = User.query.filter_by(
                telegram_id=telegram_user.id
            ).first()

            if not user:
                await query.message.reply_text(
                    "Please send /start first."
                )
                return

            premium_status = (
                "Active ⭐" if user.is_premium else "Free"
            )

            bot_count = User.created_bots.property.mapper.class_.query.filter_by(
                owner_id=user.id,
                is_deleted=False,
            ).count()

            text = (
                "👤 MY ACCOUNT\n\n"
                f"Name: {user.first_name or 'User'}\n"
                f"Username: @{user.username or 'Not set'}\n"
                f"Special ID: {user.special_id}\n"
                f"Premium: {premium_status}\n"
                f"Active Bots: {bot_count}"
            )

        await query.message.reply_text(text)

    elif query.data == "premium":
        await query.message.reply_text(
            "⭐ Welcome to Botworld Premium!\n\n"
            "Enjoy additional administration features, "
            "advanced bot configuration and Mini App access.\n\n"
            "To activate Premium, kindly contact @Elior_plus."
        )

    elif query.data == "create_bot":
        await query.message.reply_text(
            "🤖 CREATE BOT\n\n"
            "Open the Botworld Mini App to begin creating your bot."
        )

    elif query.data == "my_bots":
        with app.app_context():
            user = User.query.filter_by(
                telegram_id=telegram_user.id
            ).first()

            if not user:
                await query.message.reply_text(
                    "Please send /start first."
                )
                return

            bots = User.created_bots.property.mapper.class_.query.filter_by(
                owner_id=user.id,
                is_deleted=False,
            ).all()

            if not bots:
                await query.message.reply_text(
                    "You haven't created any bots yet."
                )
                return

            text = "📂 YOUR BOTS\n\n"

            for bot in bots:
                status = "🟢 Active" if bot.is_active else "🔴 Offline"
                text += (
                    f"• {bot.bot_name}\n"
                    f"  @{bot.bot_username}\n"
                    f"  {status}\n\n"
                )

        await query.message.reply_text(text)

    elif query.data == "statistics":
        await query.message.reply_text(
            "📊 Your Botworld statistics will be available "
            "in the Mini App."
        )

    elif query.data == "promotion":
        await query.message.reply_text(
            "📢 Botworld Promotion\n\n"
            "Promotion features will be available in the Mini App."
        )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    await update.effective_message.reply_text(
        "BOTWORLD HELP\n\n"
        "/start - Open the main menu\n"
        "/admin - Open administration\n"
        "/help - View help"
    )


async def post_init(application: Application):
    logger.info("Botworld Telegram bot initialized.")


def build_application():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing.")

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(
        CallbackQueryHandler(button_handler)
    )

    return application


def main():
    telegram_app = build_application()

    logger.info("Starting Botworld polling...")
    telegram_app.run_polling(
        allowed_updates=Update.ALL_TYPES
    )


if __name__ == "__main__":
    main()
