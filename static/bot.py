
import os
import logging
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)

from app import db, User, generate_special_id

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

OWNER_ID = os.getenv("OWNER_TELEGRAM_ID")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    telegram_user = update.effective_user

    with db.engine.begin() as connection:
        user = User.query.filter_by(
            telegram_id=str(telegram_user.id)
        ).first()

        if not user:
            user = User(
                telegram_id=str(telegram_user.id),
                username=telegram_user.username,
                full_name=telegram_user.full_name,
                special_id=generate_special_id()
            )
            db.session.add(user)
            db.session.commit()

        special_id = user.special_id

    keyboard = [
        [
            InlineKeyboardButton(
                "Open Mini App",
                web_app={"url": os.getenv("MINI_APP_URL", "https://example.com")}
            )
        ],
        [
            InlineKeyboardButton(
                "Contact Support",
                url="https://t.me/Elior_plus"
            )
        ]
    ]

    await update.message.reply_text(
        "Welcome to Botworld!\n\n"
        f"Your Botworld Special User ID: {special_id}\n\n"
        "Create and manage your Telegram bots with Botworld.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not OWNER_ID or str(update.effective_user.id) != OWNER_ID:
        await update.message.reply_text("You are not authorized.")
        return

    await update.message.reply_text(
        "Welcome to the Botworld Owner Admin Panel."
    )


def main():
    token = os.getenv("BOT_TOKEN")

    if not token:
        raise RuntimeError("BOT_TOKEN is missing.")

    application = Application.builder().token(token).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin))

    logger.info("Botworld Telegram bot is starting.")
    application.run_polling()


if __name__ == "__main__":
    main()
