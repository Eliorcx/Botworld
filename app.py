import os
import re
import json
import shutil
import subprocess
import tempfile
import base64
import hmac
import hashlib
import secrets
import urllib.parse
from html import escape as html_escape
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps

import requests
from flask import Flask, jsonify, request, send_from_directory, Response, g
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
from cryptography.fernet import Fernet, InvalidToken


# --------------------------------------------------
# APP CONFIGURATION
# --------------------------------------------------

app = Flask(__name__, static_folder="static", static_url_path="")

database_url = os.getenv("DATABASE_URL", "").strip()

if database_url.startswith("postgres://"):
    database_url = database_url.replace(
        "postgres://", "postgresql+psycopg://", 1
    )

if database_url.startswith("postgresql://"):
    database_url = database_url.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )

app.config["SQLALCHEMY_DATABASE_URI"] = database_url or "sqlite:///botworld.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY")

if not app.config["SECRET_KEY"]:
    raise RuntimeError("SECRET_KEY must be configured in Render.")

db = SQLAlchemy(app)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "Elior_plus").strip()

FERNET_KEY = os.getenv("FERNET_KEY", "").strip()

if not FERNET_KEY:
    raise RuntimeError("FERNET_KEY must be configured in Render.")

cipher = Fernet(FERNET_KEY.encode())


# --------------------------------------------------
# DATABASE MODELS
# --------------------------------------------------

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(db.BigInteger, unique=True, nullable=False)
    special_id = db.Column(db.String(8), unique=True, nullable=False)
    username = db.Column(db.String(100))
    first_name = db.Column(db.String(150))
    premium_until = db.Column(db.DateTime(timezone=True))
    premium_activated_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )

    @property
    def is_premium(self):
        if not self.premium_until:
            return False

        expiry = self.premium_until
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)

        return expiry > datetime.now(timezone.utc)


class CreatedBot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.BigInteger, unique=True, nullable=False)
    name = db.Column(db.String(150), nullable=False)
    username = db.Column(db.String(100), nullable=False)
    encrypted_token = db.Column(db.Text, nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    active = db.Column(db.Boolean, default=True)
    deleted = db.Column(db.Boolean, default=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )

    owner = db.relationship("User", backref="created_bots")


class BotProcessedUpdate(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    update_id = db.Column(db.BigInteger, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="processing")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    processed_at = db.Column(db.DateTime(timezone=True))
    __table_args__ = (db.UniqueConstraint("bot_id", "update_id", name="uq_bot_processed_update"),)


class BotMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    telegram_id = db.Column(db.BigInteger, nullable=False)
    username = db.Column(db.String(100))
    first_name = db.Column(db.String(150))
    balance = db.Column(db.Numeric(18, 2), default=0)
    verified = db.Column(db.Boolean, default=False)
    referred_by = db.Column(db.BigInteger)
    last_bonus_at = db.Column(db.DateTime(timezone=True))
    device_verified = db.Column(db.Boolean, default=False)
    start_count = db.Column(db.Integer, default=0)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )
    __table_args__ = (db.UniqueConstraint("bot_id", "telegram_id", name="uq_bot_member_identity"),)


class BotDevice(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    device_id = db.Column(db.String(80), nullable=False)
    telegram_id = db.Column(db.BigInteger, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.UniqueConstraint("bot_id", "device_id", name="uq_bot_device_identity"),)


class BotReferralReward(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    referrer_telegram_id = db.Column(db.BigInteger, nullable=False)
    referred_telegram_id = db.Column(db.BigInteger, nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.UniqueConstraint("bot_id", "referred_telegram_id", name="uq_bot_referral_once"),)


class BotTask(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, default="")
    link = db.Column(db.String(1000), default="")
    reward = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    success_message = db.Column(db.String(500), default="Task completed successfully.")
    task_type = db.Column(db.String(20), default="link")
    active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class BotTaskCompletion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    task_id = db.Column(db.Integer, db.ForeignKey("bot_task.id"), nullable=False)
    telegram_id = db.Column(db.BigInteger, nullable=False)
    reward = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    completed_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    __table_args__ = (db.UniqueConstraint("bot_id", "task_id", "telegram_id", name="uq_bot_task_completion"),)


class BotWithdrawal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    telegram_id = db.Column(db.BigInteger, nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    currency = db.Column(db.String(12), nullable=False)
    details = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="pending")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class BotGiftCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    code = db.Column(db.String(80), nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    max_uses = db.Column(db.Integer, default=1)
    uses = db.Column(db.Integer, default=0)
    active = db.Column(db.Boolean, default=True)
    __table_args__ = (db.UniqueConstraint("bot_id", "code", name="uq_bot_gift_code"),)


class BotConfiguration(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer, db.ForeignKey("created_bot.id"), unique=True
    )
    settings = db.Column(db.JSON, default=dict)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


class BotAdmin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"))
    telegram_id = db.Column(db.BigInteger, nullable=False)
    permissions = db.Column(db.JSON, default=dict)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


class CommunityMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    message = db.Column(db.Text, nullable=False)
    reply_to_id = db.Column(db.Integer, db.ForeignKey("community_message.id"))
    message_type = db.Column(db.String(20), default="text")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    sender = db.relationship("User")
    reply_to = db.relationship("CommunityMessage", remote_side=[id], uselist=False)


class AIProject(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    name = db.Column(db.String(180), nullable=False)
    project_type = db.Column(db.String(30), default="undetermined")
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"))
    status = db.Column(db.String(20), default="planning")
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class AIProjectAttachment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("ai_project.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    file_name = db.Column(db.String(255), nullable=False)
    mime_type = db.Column(db.String(100), nullable=False)
    data = db.Column(db.LargeBinary, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class AIProjectMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("ai_project.id"), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    attachment_id = db.Column(db.Integer, db.ForeignKey("ai_project_attachment.id"))
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class AIProjectArtifact(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("ai_project.id"), nullable=False)
    file_name = db.Column(db.String(180), nullable=False)
    language = db.Column(db.String(40), default="text")
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class PublishedApp(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("ai_project.id"), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    slug = db.Column(db.String(100), unique=True, nullable=False)
    title = db.Column(db.String(180), nullable=False)
    html_content = db.Column(db.Text, nullable=False)
    css_content = db.Column(db.Text, default="")
    js_content = db.Column(db.Text, default="")
    published = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class AIJob(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("ai_project.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    prompt = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="queued")
    attempts = db.Column(db.Integer, default=0)
    next_retry_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_error_code = db.Column(db.String(40))
    job_type = db.Column(db.String(30), default="conversation")
    public_base_url = db.Column(db.String(500))
    attachment_id = db.Column(db.Integer, db.ForeignKey("ai_project_attachment.id"))
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class SupportMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"))
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"))
    message = db.Column(db.Text, nullable=False)
    reply = db.Column(db.Text)
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


class AppSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.JSON)


# --------------------------------------------------
# GENERAL HELPERS
# --------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def enforce_user_plan(user):
    banned_row = AppSetting.query.filter_by(key="botworld_banned_users").first()
    banned_ids = banned_row.value if banned_row and isinstance(banned_row.value, list) else []
    if user.telegram_id in [int(item) for item in banned_ids]:
        return
    key = f"premium_overflow_bots:{user.id}"
    overflow_row = AppSetting.query.filter_by(key=key).first()
    if user.is_premium:
        if overflow_row and isinstance(overflow_row.value, list):
            still_stopped = []
            for bot_id in overflow_row.value:
                bot = CreatedBot.query.filter_by(id=int(bot_id), owner_id=user.id, deleted=False).first()
                if bot:
                    try:
                        started = configure_created_bot_webhook(bot, decrypt_token(bot.encrypted_token))
                    except Exception:
                        started = False
                    if not started:
                        bot.active = False
                        still_stopped.append(bot.id)
            if still_stopped:
                overflow_row.value = still_stopped
            else:
                db.session.delete(overflow_row)
            db.session.commit()
        return
    active_bots = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).order_by(CreatedBot.created_at.asc(), CreatedBot.id.asc()).all()
    if len(active_bots) <= 6:
        return
    overflow = active_bots[6:]
    for bot in overflow:
        try:
            telegram_request("deleteWebhook", token=decrypt_token(bot.encrypted_token), payload={"drop_pending_updates": False})
        except Exception:
            pass
        bot.active = False
    if overflow_row:
        overflow_row.value = [bot.id for bot in overflow]
    else:
        db.session.add(AppSetting(key=key, value=[bot.id for bot in overflow]))
    db.session.commit()


def generate_special_id():
    for _ in range(100):
        special_id = "BW" + str(secrets.randbelow(900000) + 100000)
        if not User.query.filter_by(special_id=special_id).first():
            return special_id

    raise RuntimeError("Could not generate a unique user ID.")


def encrypt_token(token):
    return cipher.encrypt(token.encode()).decode()


def decrypt_token(token):
    try:
        return cipher.decrypt(token.encode()).decode()
    except InvalidToken:
        raise ValueError("Stored bot token cannot be decrypted.")


def telegram_request(method, token=None, payload=None):
    token = token or BOT_TOKEN

    if not token:
        raise RuntimeError("Telegram bot token is not configured.")

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/{method}",
            json=payload or {},
            timeout=20
        )
    except requests.RequestException:
        raise RuntimeError(f"Telegram request failed during {method}.") from None

    if response.status_code >= 400:
        raise RuntimeError(f"Telegram returned HTTP {response.status_code} during {method}.")
    try:
        data = response.json()
    except ValueError:
        raise RuntimeError(f"Telegram returned an unreadable response during {method}.") from None

    if not data.get("ok"):
        raise ValueError(data.get("description", "Telegram request failed."))

    return data["result"]


def verify_webapp_data_for_token(init_data, token):
    if not init_data or not token:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None
        auth_date = int(parsed.get("auth_date", "0"))
        if auth_date <= 0 or abs(int(datetime.now(timezone.utc).timestamp()) - auth_date) > 86400:
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hash, received_hash):
            return None
        user_data = json.loads(parsed.get("user", "{}"))
        return user_data if user_data.get("id") else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def verify_telegram_init_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        parsed = dict(urllib.parse.parse_qsl(
            init_data, keep_blank_values=True
        ))

        received_hash = parsed.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(parsed.get("auth_date", "0"))

        if auth_date <= 0:
            return None

        if abs(int(datetime.now(timezone.utc).timestamp()) - auth_date) > 86400:
            return None

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(parsed.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user_data = json.loads(parsed.get("user", "{}"))

        if not user_data.get("id"):
            return None

        return user_data

    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def get_authenticated_user():
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    telegram_user = verify_telegram_init_data(init_data)

    if not telegram_user:
        return None

    user = User.query.filter_by(
        telegram_id=int(telegram_user["id"])
    ).first()

    if not user:
        user = User(
            telegram_id=int(telegram_user["id"]),
            special_id=generate_special_id(),
            username=telegram_user.get("username"),
            first_name=telegram_user.get("first_name", "User")
        )
        db.session.add(user)
        db.session.commit()
    else:
        user.username = telegram_user.get("username")
        user.first_name = telegram_user.get("first_name", user.first_name)
        db.session.commit()

    enforce_user_plan(user)
    return user


def require_user(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        user = get_authenticated_user()

        if not user:
            return jsonify({
                "ok": False,
                "error": "Telegram authentication failed."
            }), 401

        banned_setting = AppSetting.query.filter_by(key="botworld_banned_users").first()
        banned_ids = banned_setting.value if banned_setting and isinstance(banned_setting.value, list) else []
        if user.telegram_id in [int(item) for item in banned_ids]:
            return jsonify({"ok": False, "error": "Your account has been banned. All features have been stopped."}), 403

        # Mini App access is deliberately restricted server-side while the
        # platform owner is testing the unreleased workspace.
        if not is_owner(user):
            return jsonify({
                "ok": False,
                "error": "Coming Soon! The BOT WORLD Mini App has not been released yet."
            }), 403

        return function(user, *args, **kwargs)

    return wrapper


def require_premium(user):
    if not user.is_premium:
        return jsonify({
            "ok": False,
            "error": "An active Premium membership is required."
        }), 403

    return None


def bot_to_dict(bot):
    return {
        "id": bot.id,
        "name": bot.name,
        "username": bot.username,
        "active": bot.active,
        "deleted": bot.deleted,
        "created_at": bot.created_at.isoformat() if bot.created_at else None,
        "total_users": BotMember.query.filter_by(bot_id=bot.id, verified=True).count()
    }


# --------------------------------------------------
# WEBSITE
# --------------------------------------------------

@app.get("/")
def home():
    return send_from_directory("static", "index.html")


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "Botworld"})


@app.get("/device/<int:bot_id>")
def device_verification_page(bot_id):
    return send_from_directory("static", "device.html")


@app.post("/api/bots/<int:bot_id>/device/register")
def register_bot_device(bot_id):
    bot = CreatedBot.query.filter_by(id=bot_id, deleted=False, active=True).first()
    if not bot:
        return jsonify({"ok": False, "error": "Bot not found or inactive."}), 404
    config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
    settings = config.settings if config and isinstance(config.settings, dict) else {}
    # A referred account must register a device before it can earn a referral reward,
    # even when the owner has disabled the general access-verification switch.
    data = request.get_json(silent=True) or {}
    device_id = str(data.get("device_id", "")).strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", device_id):
        return jsonify({"ok": False, "error": "Invalid device registration."}), 400
    telegram_user = verify_webapp_data_for_token(
        request.headers.get("X-Telegram-Init-Data", ""),
        decrypt_token(bot.encrypted_token),
    )
    if not telegram_user:
        return jsonify({"ok": False, "error": "Telegram verification failed. Open this page inside the bot."}), 401
    telegram_id = int(telegram_user["id"])
    member = BotMember.query.filter_by(bot_id=bot.id, telegram_id=telegram_id, verified=True).first()
    if not member:
        return jsonify({"ok": False, "error": "Complete the bot's channel verification first."}), 403
    existing = BotDevice.query.filter_by(bot_id=bot.id, device_id=device_id).first()
    if existing and existing.telegram_id != telegram_id:
        return jsonify({"ok": False, "error": "This device is already registered to another Telegram account for this bot."}), 409
    if not existing:
        db.session.add(BotDevice(bot_id=bot.id, device_id=device_id, telegram_id=telegram_id))
    member.device_verified = True
    referral_notice = None
    if member.referred_by and member.referred_by != telegram_id:
        prior_reward = BotReferralReward.query.filter_by(
            bot_id=bot.id,
            referred_telegram_id=telegram_id
        ).first()
        referrer = BotMember.query.filter_by(
            bot_id=bot.id,
            telegram_id=member.referred_by,
            verified=True
        ).first()
        if not prior_reward and referrer:
            amount = Decimal(str(settings.get("referral_reward", "0")))
            db.session.add(BotReferralReward(
                bot_id=bot.id,
                referrer_telegram_id=referrer.telegram_id,
                referred_telegram_id=telegram_id,
                amount=amount,
            ))
            if amount > 0:
                referrer.balance = (referrer.balance or Decimal("0")) + amount
                referral_notice = (referrer.telegram_id, amount)
    db.session.commit()
    if referral_notice:
        try:
            created_bot_send(
                bot,
                referral_notice[0],
                f"🎉 Your referral completed device verification. Reward added: {referral_notice[1]} {settings.get('currency') or os.getenv('DEFAULT_CURRENCY', 'NGN')}.",
            )
        except Exception:
            pass
    return jsonify({"ok": True, "message": "Device verified. Return to your bot and send /start."})


@app.get("/api/status")
def status():
    return jsonify({
        "ok": True,
        "service": "Botworld",
        "database": "configured",
        "mini_app": bool(MINI_APP_URL)
    })


# --------------------------------------------------
# AUTHENTICATION AND DASHBOARD
# --------------------------------------------------

@app.get("/api/me")
@require_user
def get_me(user):
    return jsonify({
        "ok": True,
        "user": {
            "special_id": user.special_id,
            "username": user.username,
            "first_name": user.first_name,
            "premium": user.is_premium,
            "premium_until": (
                user.premium_until.isoformat()
                if user.premium_until else None
            )
        }
    })


@app.get("/api/dashboard")
@require_user
def dashboard(user):
    bots = CreatedBot.query.filter_by(
        owner_id=user.id,
        deleted=False
    ).all()

    return jsonify({
        "ok": True,
        "special_id": user.special_id,
        "telegram_id": user.telegram_id,
        "account_plan": "Premium" if user.is_premium else "Free",
        "premium": user.is_premium,
        "premium_until": (
            user.premium_until.isoformat()
            if user.premium_until else None
        ),
        "active_bots": sum(1 for bot in bots if bot.active),
        "total_bots": len(bots),
        "deleted_bots": CreatedBot.query.filter_by(
            owner_id=user.id,
            deleted=True
        ).count()
    })


@app.get("/api/stats")
@require_user
def platform_statistics(user):
    return jsonify({
        "ok": True,
        "total_users": User.query.count(),
        "total_bots": CreatedBot.query.filter_by(deleted=False).count(),
        "deleted_bots": CreatedBot.query.filter_by(deleted=True).count(),
        "active_bots": CreatedBot.query.filter_by(deleted=False, active=True).count(),
        "premium_users": User.query.filter(User.premium_until > utcnow()).count(),
        "created_by": "BOT WORLD",
    })


@app.get("/api/premium")
@require_user
def premium_details(user):
    expiry = user.premium_until
    activated = user.premium_activated_at
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if activated and activated.tzinfo is None:
        activated = activated.replace(tzinfo=timezone.utc)
    return jsonify({
        "ok": True,
        "active": user.is_premium,
        "activated_at": activated.isoformat() if activated else None,
        "expires_at": expiry.isoformat() if expiry else None,
        "contact_url": "https://t.me/Elior_plus",
        "features": [
            "Unlimited bot creation",
            "No watermark",
            "Customizable statistics",
            "No channel restrictions",
        ],
    })


# --------------------------------------------------
# MY BOTS
# --------------------------------------------------

@app.get("/api/bots")
@require_user
def my_bots(user):
    bots = CreatedBot.query.filter_by(
        owner_id=user.id,
        deleted=False
    ).order_by(CreatedBot.created_at.desc()).all()

    return jsonify({
        "ok": True,
        "bots": [bot_to_dict(bot) for bot in bots]
    })


@app.get("/api/bots/<int:bot_id>")
@require_user
def bot_details(user, bot_id):
    bot = CreatedBot.query.filter_by(
        id=bot_id,
        owner_id=user.id,
        deleted=False
    ).first()

    if not bot:
        return jsonify({"ok": False, "error": "Bot not found."}), 404

    return jsonify({
        "ok": True,
        "bot": bot_to_dict(bot)
    })


@app.post("/api/bots/connect")
@require_user
def connect_bot(user):
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()

    if not token or len(token) > 200:
        return jsonify({
            "ok": False,
            "error": "Enter a valid BotFather API token."
        }), 400

    try:
        telegram_bot = telegram_request("getMe", token=token)
    except Exception:
        return jsonify({
            "ok": False,
            "error": "Telegram could not validate this bot token."
        }), 400

    active_count = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
    if not user.is_premium and active_count >= 6:
        return jsonify({
            "ok": False,
            "error": "Your Free plan allows up to 6 active bots. Contact @Elior_plus for Premium information."
        }), 403

    existing = CreatedBot.query.filter_by(
        bot_id=int(telegram_bot["id"])
    ).first()

    if existing:
        return jsonify({
            "ok": False,
            "error": "This bot is already registered."
        }), 409

    bot = CreatedBot(
        bot_id=int(telegram_bot["id"]),
        name=telegram_bot.get("first_name", "Bot"),
        username=telegram_bot["username"],
        encrypted_token=encrypt_token(token),
        owner_id=user.id
    )

    db.session.add(bot)
    db.session.flush()

    db.session.add(BotConfiguration(
        bot_id=bot.id,
        settings={}
    ))

    db.session.commit()
    runtime_active = configure_created_bot_webhook(bot, token)

    return jsonify({
        "ok": True,
        "message": "Bot connected and started." if runtime_active else "Token validated and stored. Add WEBHOOK_BASE_URL to activate the bot runtime.",
        "bot": bot_to_dict(bot)
    })


@app.post("/api/bots/<int:bot_id>/token")
@require_user
def reveal_bot_token(user, bot_id):
    bot = CreatedBot.query.filter_by(
        id=bot_id,
        owner_id=user.id,
        deleted=False
    ).first()
    if not bot:
        return jsonify({"ok": False, "error": "Bot not found."}), 404
    try:
        token = decrypt_token(bot.encrypted_token)
    except ValueError:
        return jsonify({"ok": False, "error": "The stored token could not be decrypted."}), 500
    app.logger.info("Bot token revealed by owner user_id=%s bot_id=%s", user.id, bot.id)
    return jsonify({"ok": True, "token": token})


@app.post("/api/bots/<int:bot_id>/toggle")
@require_user
def toggle_bot(user, bot_id):
    bot = CreatedBot.query.filter_by(
        id=bot_id,
        owner_id=user.id,
        deleted=False
    ).first()

    if not bot:
        return jsonify({"ok": False, "error": "Bot not found."}), 404

    if not bot.active and not user.is_premium:
        active_count = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
        if active_count >= 6:
            return jsonify({"ok": False, "error": "Your Free plan allows up to 6 active bots."}), 403
    bot.active = not bot.active
    db.session.commit()

    return jsonify({
        "ok": True,
        "active": bot.active
    })


@app.post("/api/bots/<int:bot_id>/delete")
@require_user
def delete_bot(user, bot_id):
    bot = CreatedBot.query.filter_by(
        id=bot_id,
        owner_id=user.id,
        deleted=False
    ).first()

    if not bot:
        return jsonify({"ok": False, "error": "Bot not found."}), 404

    bot.deleted = True
    bot.active = False
    db.session.commit()

    return jsonify({
        "ok": True,
        "message": "Bot disconnected from Botworld."
    })


# --------------------------------------------------
# START BOT SEARCH
# --------------------------------------------------

@app.get("/api/bots/search")
@require_user
def search_bot(user):
    query = request.args.get("q", "").strip().lstrip("@")

    if not query:
        return jsonify({"ok": False, "error": "Enter a bot username."}), 400

    bot = CreatedBot.query.filter(
        db.func.lower(CreatedBot.username) == query.lower(),
        CreatedBot.deleted.is_(False)
    ).first()

    if not bot:
        return jsonify({
            "ok": True,
            "found": False,
            "message": "This bot was not created by Botworld."
        })

    return jsonify({
        "ok": True,
        "found": True,
        "bot": {
            "name": bot.name,
            "username": bot.username,
            "created_by": bot.owner.username or bot.owner.special_id,
            "created_at": bot.created_at.isoformat(),
            "active": bot.active,
            "total_users": BotMember.query.filter_by(bot_id=bot.id, verified=True).count()
        }
    })


# --------------------------------------------------
# COMMUNITY CHAT
# --------------------------------------------------

@app.get("/api/community/messages")
@require_user
def community_messages(user):
    messages = CommunityMessage.query.order_by(CommunityMessage.created_at.desc()).limit(100).all()
    messages.reverse()
    return jsonify({"ok": True, "messages": [{
        "id": item.id,
        "user": item.sender.username or item.sender.first_name or item.sender.special_id,
        "special_id": item.sender.special_id,
        "message": item.message,
        "reply_to_id": item.reply_to_id,
        "reply_to": item.reply_to.message[:160] if item.reply_to else None,
        "message_type": item.message_type,
        "created_at": item.created_at.isoformat(),
    } for item in messages]})


@app.post("/api/community/messages")
@require_user
def create_community_message(user):
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()
    reply_to_id = data.get("reply_to_id")
    if ai_request_is_restricted(message):
        return jsonify({"ok": False, "error": "That message cannot be posted."}), 400
    if not message or len(message) > 2000:
        return jsonify({"ok": False, "error": "Enter a message of up to 2000 characters."}), 400
    reply_to = None
    if reply_to_id is not None:
        reply_to = db.session.get(CommunityMessage, int(reply_to_id))
        if not reply_to:
            return jsonify({"ok": False, "error": "The message you are replying to was not found."}), 404
    message_type = "sticker" if data.get("message_type") == "sticker" else "text"
    if message_type == "sticker" and len(message) > 12:
        return jsonify({"ok": False, "error": "Invalid sticker."}), 400
    item = CommunityMessage(user_id=user.id, message=message, reply_to_id=reply_to.id if reply_to else None, message_type=message_type)
    db.session.add(item)
    db.session.commit()
    return jsonify({"ok": True, "id": item.id})


# --------------------------------------------------
# AI PROJECT WORKSPACE
# --------------------------------------------------

def infer_project_type(prompt):
    text_value = prompt.lower()
    if "mini app" in text_value or "mini-app" in text_value or "telegram web app" in text_value:
        return "mini_app"
    if "website" in text_value or "web site" in text_value or "landing page" in text_value or "web app" in text_value:
        return "website"
    if "bot" in text_value:
        return "telegram_bot"
    return "undetermined"


def contains_telegram_bot_token(value):
    return bool(re.search(r"[0-9]{5,}:[A-Za-z0-9_-]{20,}", str(value or "")))


def ai_request_is_restricted(prompt):
    text_value = prompt.lower()
    restricted_terms = (
        "casino", "sports betting", "sportsbook", "wagering", "betting app",
        "gambling", "weapon", "firearm", "explosive", "drug marketplace",
        "alcohol store", "liquor store", "beer shop", "wine shop",
        "vape shop", "nicotine", "tobacco shop", "cigarette sales",
        "marijuana dispensary", "cannabis shop", "thc products",
        "adult content", "pornography", "dangerous challenge",
    )
    excluded_project_types = (
        "ai chatbot", "chatbot", "conversational ai", "bot creator platform",
        "bot builder platform", "group bot",
    )
    return any(term in text_value for term in restricted_terms + excluded_project_types)


def groq_project_reply(project, prompt):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None, "missing_key"
    history = AIProjectMessage.query.filter_by(project_id=project.id).order_by(AIProjectMessage.created_at.asc()).limit(24).all()
    messages = [{
        "role": "system",
        "content": (
            "You are the BOT WORLD project-building assistant. Help users plan and build ordinary Telegram bots, "
            "Telegram Mini Apps, and websites. Do not design gambling, betting, weapons, dangerous or age-restricted "
            "services, AI chatbot products, bot-creator platforms, or group bots. For a new Telegram bot, ask for its "
            "username, then ask the user to submit its BotFather token only through the secure token field, never in "
            "chat. Ask for a project name and clarify the requested features one step at a time. Support English, "
            "Chinese, Nigerian Pidgin, and other languages. Keep each project isolated. Do not claim a project is "
            "published until a real deployment has succeeded. If the request is for an existing project, tell the "
            "user to continue it from History. For Telegram bots, implement only features supported by BOT WORLD's "
            "current runtime and explain unsupported requests before claiming they are built. Be honest about what "
            "is implemented versus planned."
        )
    }]
    has_image = False
    for item in history:
        if item.role == "assistant" and item.content.startswith("Your request has been saved."):
            continue
        attachment = db.session.get(AIProjectAttachment, item.attachment_id) if item.attachment_id else None
        if attachment and attachment.mime_type.startswith("image/"):
            has_image = True
            image_data = base64.b64encode(attachment.data).decode("ascii")
            messages.append({
                "role": item.role,
                "content": [
                    {"type": "text", "text": item.content},
                    {"type": "image_url", "image_url": {"url": f"data:{attachment.mime_type};base64,{image_data}"}},
                ],
            })
        else:
            messages.append({"role": item.role, "content": item.content})
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct") if has_image else os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": messages,
            "temperature": 0.3,
        },
        timeout=45,
    )
    if response.status_code == 429:
        return None, "rate_limited"
    response.raise_for_status()
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        return None, "empty_response"
    return choices[0]["message"]["content"], None


def create_or_queue_ai_job(user, project, prompt, job_type="conversation", public_base_url=None, attachment_id=None):
    job = AIJob(
        user_id=user.id,
        project_id=project.id,
        prompt=prompt,
        status="queued",
        attempts=0,
        next_retry_at=utcnow(),
        job_type=job_type,
        public_base_url=public_base_url,
        attachment_id=attachment_id,
    )
    db.session.add(job)
    db.session.commit()
    AIProjectMessage.query.filter_by(project_id=project.id, role="assistant").count()
    db.session.add(AIProjectMessage(
        project_id=project.id,
        role="assistant",
        content="Your request has been saved. AI capacity is temporarily unavailable; BOT WORLD will resume it automatically.",
    ))
    db.session.commit()
    return job


@app.get("/api/ai/projects")
@require_user
def list_ai_projects(user):
    projects = AIProject.query.filter_by(user_id=user.id).order_by(AIProject.updated_at.desc()).all()
    return jsonify({"ok": True, "projects": [{
        "id": item.id,
        "name": item.name,
        "project_type": item.project_type,
        "status": item.status,
        "updated_at": item.updated_at.isoformat(),
    } for item in projects]})


@app.post("/api/ai/projects")
@require_user
def create_ai_project(user):
    data = request.get_json(silent=True) or {}
    prompt = str(data.get("prompt", "")).strip()
    if not prompt or len(prompt) > 12000:
        return jsonify({"ok": False, "error": "Describe your new project in up to 12000 characters."}), 400
    if ai_request_is_restricted(prompt):
        return jsonify({"ok": False, "error": "BOT WORLD AI cannot create that type of project. Describe an ordinary bot, Mini App, or website instead."}), 400
    project = AIProject(user_id=user.id, name=prompt[:90], project_type=infer_project_type(prompt), status="planning")
    db.session.add(project)
    db.session.flush()
    db.session.add(AIProjectMessage(project_id=project.id, role="user", content=prompt))
    db.session.commit()
    try:
        answer, error_code = groq_project_reply(project, prompt)
    except requests.RequestException:
        answer, error_code = None, "temporarily_unavailable"
    if error_code:
        create_or_queue_ai_job(user, project, prompt)
        project.status = "queued"
        db.session.commit()
        return jsonify({"ok": True, "queued": True, "project_id": project.id, "project_type": project.project_type, "message": "Your project request is saved and queued. It will resume when AI capacity is available."}), 202
    db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=answer))
    project.status = "planning"
    db.session.commit()
    return jsonify({"ok": True, "queued": False, "project_id": project.id, "project_type": project.project_type, "reply": answer})


@app.post("/api/ai/projects/<int:project_id>/connect-bot")
@require_user
def connect_ai_project_bot(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    if project.project_type not in ("telegram_bot", "mini_app"):
        return jsonify({"ok": False, "error": "Secure bot connection is only for Telegram bot and Mini App projects."}), 400
    data = request.get_json(silent=True) or {}
    token = str(data.get("token", "")).strip()
    if not token or len(token) > 200 or ":" not in token:
        return jsonify({"ok": False, "error": "Enter a valid BotFather token."}), 400
    try:
        details = telegram_request("getMe", token=token)
    except Exception:
        return jsonify({"ok": False, "error": "Telegram could not validate this bot token."}), 400
    existing = CreatedBot.query.filter_by(bot_id=int(details["id"])).first()
    if existing and existing.owner_id != user.id:
        return jsonify({"ok": False, "error": "This bot is already connected to another BOT WORLD account."}), 409
    if existing and existing.deleted:
        return jsonify({"ok": False, "error": "This bot was deleted from BOT WORLD. Connect a different bot."}), 409
    if project.bot_id and (not existing or project.bot_id != existing.id):
        return jsonify({"ok": False, "error": "This project already has a different Telegram bot connected."}), 409
    if existing:
        bot = existing
    else:
        active_count = CreatedBot.query.filter_by(owner_id=user.id, deleted=False, active=True).count()
        if not user.is_premium and active_count >= 6:
            return jsonify({"ok": False, "error": "Your Free plan allows up to 6 active bots."}), 403
        bot = CreatedBot(
            bot_id=int(details["id"]),
            name=details.get("first_name", "Telegram Bot"),
            username=details["username"],
            encrypted_token=encrypt_token(token),
            owner_id=user.id,
            active=False,
            deleted=False,
        )
        db.session.add(bot)
        db.session.flush()
        db.session.add(BotConfiguration(bot_id=bot.id, settings={}))
        db.session.commit()
    project.bot_id = bot.id
    project.status = "bot_connected"
    db.session.commit()
    try:
        runtime_active = configure_created_bot_webhook(bot, token)
    except Exception:
        runtime_active = False
    return jsonify({
        "ok": True,
        "bot": {"name": bot.name, "username": bot.username},
        "runtime_active": runtime_active,
        "message": "Telegram bot connected and started." if runtime_active else "Token validated and stored securely. Configure WEBHOOK_BASE_URL to activate the bot runtime.",
    })


@app.post("/api/ai/projects/<int:project_id>/attachments")
@require_user
def upload_ai_project_image(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify({"ok": False, "error": "Choose an image first."}), 400
    mime_type = (uploaded.mimetype or "").lower()
    if mime_type not in ("image/jpeg", "image/png", "image/webp"):
        return jsonify({"ok": False, "error": "Use a JPG, PNG or WebP image."}), 400
    content = uploaded.read(5 * 1024 * 1024 + 1)
    if not content or len(content) > 5 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Image size must be 5 MB or less."}), 413
    attachment = AIProjectAttachment(
        project_id=project.id,
        user_id=user.id,
        file_name=(uploaded.filename or "project-image")[:255],
        mime_type=mime_type,
        data=content,
    )
    db.session.add(attachment)
    db.session.flush()
    db.session.add(AIProjectMessage(
        project_id=project.id,
        role="user",
        content="Please inspect this image and use it as a reference for my project.",
        attachment_id=attachment.id,
    ))
    project.updated_at = utcnow()
    db.session.commit()
    try:
        answer, error_code = groq_project_reply(project, "Please inspect the attached image and explain how it should be used in this project.")
    except requests.RequestException:
        answer, error_code = None, "temporary_failure"
    if error_code:
        create_or_queue_ai_job(user, project, "Please inspect the attached image and use it in this project.")
        project.status = "queued"
        db.session.commit()
        return jsonify({"ok": True, "queued": True, "message": "Image saved to this project. AI review is queued."}), 202
    db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=answer))
    db.session.commit()
    return jsonify({"ok": True, "queued": False, "reply": answer})


@app.post("/api/ai/projects/<int:project_id>/voice")
@require_user
def upload_ai_voice_note(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify({"ok": False, "error": "Record or choose a voice note first."}), 400
    mime_type = (uploaded.mimetype or "").lower()
    allowed = ("audio/ogg", "audio/webm", "audio/mpeg", "audio/wav", "audio/mp4", "audio/x-wav")
    if mime_type not in allowed:
        return jsonify({"ok": False, "error": "Use an OGG, WebM, MP3, WAV or M4A voice note."}), 400
    content = uploaded.read(10 * 1024 * 1024 + 1)
    if not content or len(content) > 10 * 1024 * 1024:
        return jsonify({"ok": False, "error": "Voice note size must be 10 MB or less."}), 413
    attachment = AIProjectAttachment(
        project_id=project.id,
        user_id=user.id,
        file_name=(uploaded.filename or "voice-note")[:255],
        mime_type=mime_type,
        data=content,
    )
    db.session.add(attachment)
    db.session.flush()
    db.session.add(AIProjectMessage(
        project_id=project.id,
        role="user",
        content="Voice note received. Transcription is queued.",
        attachment_id=attachment.id,
    ))
    db.session.commit()
    create_or_queue_ai_job(
        user,
        project,
        "Transcribe the attached voice note and continue helping with the project.",
        job_type="voice_transcription",
        attachment_id=attachment.id,
    )
    project.status = "queued"
    db.session.commit()
    return jsonify({"ok": True, "queued": True, "message": "Voice note saved. Transcription will resume automatically."}), 202


@app.get("/api/ai/projects/<int:project_id>")
@require_user
def get_ai_project(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    messages = AIProjectMessage.query.filter_by(project_id=project.id).order_by(AIProjectMessage.created_at.asc()).all()
    serialized_messages = []
    for item in messages:
        attachment = db.session.get(AIProjectAttachment, item.attachment_id) if item.attachment_id else None
        serialized_messages.append({
            "role": item.role,
            "content": item.content,
            "created_at": item.created_at.isoformat(),
            "attachment": ({
                "id": attachment.id,
                "file_name": attachment.file_name,
                "mime_type": attachment.mime_type,
            } if attachment else None),
        })
    return jsonify({
        "ok": True,
        "project": {"id": project.id, "name": project.name, "project_type": project.project_type, "status": project.status, "bot_id": project.bot_id},
        "messages": serialized_messages,
    })


@app.get("/api/ai/projects/<int:project_id>/attachments/<int:attachment_id>")
@require_user
def get_ai_project_attachment(user, project_id, attachment_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    attachment = AIProjectAttachment.query.filter_by(
        id=attachment_id,
        project_id=project.id,
        user_id=user.id,
    ).first()
    if not attachment:
        return jsonify({"ok": False, "error": "Attachment not found."}), 404
    response = Response(attachment.data, mimetype=attachment.mime_type)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/api/ai/projects/<int:project_id>/artifacts")
@require_user
def get_ai_project_artifacts(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    artifacts = AIProjectArtifact.query.filter_by(project_id=project.id).order_by(AIProjectArtifact.created_at.asc(), AIProjectArtifact.id.asc()).all()
    return jsonify({"ok": True, "artifacts": [{
        "id": item.id,
        "file_name": item.file_name,
        "language": item.language,
        "content": item.content,
        "created_at": item.created_at.isoformat(),
    } for item in artifacts]})


@app.post("/api/ai/projects/<int:project_id>/messages")
@require_user
def continue_ai_project(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    data = request.get_json(silent=True) or {}
    prompt = str(data.get("prompt", "")).strip()
    if not prompt or len(prompt) > 12000:
        return jsonify({"ok": False, "error": "Enter a message of up to 12000 characters."}), 400
    if contains_telegram_bot_token(prompt):
        return jsonify({"ok": False, "error": "For security, do not paste bot tokens into AI chat. Use the secure Connect Bot Token field."}), 400
    if ai_request_is_restricted(prompt):
        return jsonify({"ok": False, "error": "BOT WORLD AI cannot help build that type of project."}), 400
    previous_assistant = AIProjectMessage.query.filter_by(project_id=project.id, role="assistant").order_by(AIProjectMessage.created_at.desc()).first()
    explicit_name = re.match(r"^(?:project\s+name|name)\s*[:=-]\s*(.+)$", prompt, re.IGNORECASE)
    if explicit_name:
        project.name = explicit_name.group(1).strip()[:180]
    elif previous_assistant and "name" in previous_assistant.content.lower() and len(prompt) <= 100:
        project.name = prompt[:180]
    db.session.add(AIProjectMessage(project_id=project.id, role="user", content=prompt))
    project.updated_at = utcnow()
    db.session.commit()
    try:
        answer, error_code = groq_project_reply(project, prompt)
    except requests.RequestException:
        answer, error_code = None, "temporarily_unavailable"
    if error_code:
        create_or_queue_ai_job(user, project, prompt)
        project.status = "queued"
        db.session.commit()
        return jsonify({"ok": True, "queued": True, "message": "Your message is saved and queued. It will resume automatically."}), 202
    db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=answer))
    project.status = "planning"
    project.updated_at = utcnow()
    db.session.commit()
    return jsonify({"ok": True, "queued": False, "reply": answer})


def groq_transcribe_audio(attachment):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None, "missing_key"
    response = requests.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {api_key}"},
        files={"file": (attachment.file_name, attachment.data, attachment.mime_type)},
        data={"model": os.getenv("GROQ_STT_MODEL", "whisper-large-v3-turbo")},
        timeout=90,
    )
    if response.status_code == 429:
        return None, "rate_limited"
    response.raise_for_status()
    transcript = str(response.json().get("text", "")).strip()
    return (transcript, None) if transcript else (None, "empty_transcript")


def groq_generate_bot_config(project, prompt):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None, "missing_key"
    history = AIProjectMessage.query.filter_by(project_id=project.id).order_by(AIProjectMessage.created_at.asc()).limit(24).all()
    messages = [{
        "role": "system",
        "content": (
            "Create a configuration for an ordinary single-user Telegram bot using BOT WORLD's supported runtime. "
            "Return ONLY JSON with: name, welcome_message, daily_bonus, referral_reward, minimum_withdrawal, "
            "maximum_withdrawal, required_tasks_before_withdrawal, custom_menu, tasks. custom_menu is an array of "
            "{label, reply}; tasks is an array of {title, description, link, reward}. Do not include gambling, "
            "betting, dangerous or age-restricted services, AI chatbot products, bot-creator platforms, or group bots. "
            "Do not invent payment integrations. Use zero values to disable optional rewards. Do not invent links, "
            "credentials, or commitments. If requested behavior is not supported by this runtime, state that in the "
            "welcome_message and keep the configuration safe and honest."
        )
    }]
    for item in history:
        if item.role == "assistant" and item.content.startswith("Your request has been saved."):
            continue
        attachment = db.session.get(AIProjectAttachment, item.attachment_id) if item.attachment_id else None
        if attachment and attachment.mime_type.startswith("image/"):
            encoded = base64.b64encode(attachment.data).decode("ascii")
            messages.append({"role": item.role, "content": [
                {"type": "text", "text": item.content},
                {"type": "image_url", "image_url": {"url": f"data:{attachment.mime_type};base64,{encoded}"}},
            ]})
        else:
            messages.append({"role": item.role, "content": item.content})
    messages.append({"role": "user", "content": "Generate the final supported bot configuration now. " + prompt})
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
        timeout=90,
    )
    if response.status_code == 429:
        return None, "rate_limited"
    response.raise_for_status()
    choices = response.json().get("choices") or []
    if not choices:
        return None, "empty_response"
    try:
        generated = json.loads(choices[0]["message"]["content"])
    except (ValueError, TypeError):
        return None, "invalid_generated_output"
    if not isinstance(generated, dict):
        return None, "invalid_generated_output"
    if ai_request_is_restricted(json.dumps(generated, ensure_ascii=False)):
        return None, "restricted_output"
    return generated, None


def apply_generated_bot_config(project, owner_id, generated):
    if not project.bot_id:
        raise ValueError("bot_not_connected")
    bot = CreatedBot.query.filter_by(id=project.bot_id, owner_id=owner_id, deleted=False).first()
    if not bot:
        raise ValueError("bot_not_found")
    config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
    if not config:
        config = BotConfiguration(bot_id=bot.id, settings={})
        db.session.add(config)
    settings = dict(config.settings or {})
    settings["welcome_message"] = str(generated.get("welcome_message") or f"Welcome to {bot.name}!")[:3000]
    numeric_settings = {}
    for key in ("daily_bonus", "referral_reward", "minimum_withdrawal", "maximum_withdrawal"):
        number = Decimal(str(generated.get(key, "0")))
        if not number.is_finite() or number < 0:
            raise ValueError("invalid_numeric_setting")
        numeric_settings[key] = number
    if numeric_settings["maximum_withdrawal"] > 0 and numeric_settings["maximum_withdrawal"] < numeric_settings["minimum_withdrawal"]:
        raise ValueError("invalid_withdrawal_range")
    for key, number in numeric_settings.items():
        settings[key] = str(number)
    settings["required_tasks_before_withdrawal"] = max(0, int(generated.get("required_tasks_before_withdrawal", 0)))
    settings["currency"] = settings.get("currency") or os.getenv("DEFAULT_CURRENCY", "NGN")
    custom_menu = generated.get("custom_menu") or []
    settings["custom_menu"] = [
        {"label": str(item.get("label", ""))[:40], "reply": str(item.get("reply", ""))[:2000]}
        for item in custom_menu[:12]
        if isinstance(item, dict) and str(item.get("label", "")).strip() and str(item.get("reply", "")).strip()
    ]
    config.settings = settings
    BotTaskCompletion.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
    BotTask.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
    for item in (generated.get("tasks") or [])[:20]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()[:150]
        if not title:
            continue
        reward = Decimal(str(item.get("reward", "0")))
        if not reward.is_finite() or reward < 0:
            raise ValueError("invalid_task_reward")
        link = str(item.get("link", "")).strip()[:1000]
        if link and not (link.startswith("https://") or re.fullmatch(r"@[A-Za-z0-9_]{5,32}", link)):
            link = ""
        db.session.add(BotTask(
            bot_id=bot.id,
            title=title,
            description=str(item.get("description", ""))[:2000],
            link=link,
            reward=reward,
            task_type="channel" if "t.me/" in link or link.startswith("@") else "link",
        ))
    db.session.add(AIProjectArtifact(
        project_id=project.id,
        file_name="bot-config.json",
        language="json",
        content=json.dumps(generated, ensure_ascii=False, indent=2),
    ))
    project.status = "built"
    project.updated_at = utcnow()
    db.session.commit()
    return bot


def validate_generated_website(generated):
    html_content = str(generated.get("html", "")).strip()
    css_content = str(generated.get("css", "") or "")
    js_content = str(generated.get("js", "") or "")
    if len(html_content) < 40 or len(html_content) > 1_000_000:
        return "invalid_generated_html"
    if len(css_content) > 500_000 or len(js_content) > 500_000:
        return "generated_assets_too_large"
    if "<html" not in html_content.lower() and "<body" not in html_content.lower():
        return "invalid_generated_html"
    if js_content.strip():
        node_path = shutil.which("node")
        if node_path:
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as temporary:
                    temporary.write(js_content)
                    temporary_path = temporary.name
                result = subprocess.run(
                    [node_path, "--check", temporary_path],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if result.returncode != 0:
                    return "invalid_generated_javascript"
            except (OSError, subprocess.SubprocessError):
                return "website_validation_unavailable"
            finally:
                if temporary_path:
                    try:
                        os.unlink(temporary_path)
                    except OSError:
                        pass
        else:
            try:
                import esprima
                esprima.parseScript(js_content)
            except ImportError:
                return "website_validation_unavailable"
            except Exception:
                return "invalid_generated_javascript"
    return None


def groq_generate_website(project, prompt):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        return None, "missing_key"
    history = AIProjectMessage.query.filter_by(project_id=project.id).order_by(AIProjectMessage.created_at.asc()).limit(24).all()
    messages = [{
        "role": "system",
        "content": (
            "Generate a complete responsive website or Telegram Mini App front-end for the user's project. "
            "Return ONLY a valid JSON object with exactly these string fields: title, html, css, js. "
            "The html field must contain the page body or a complete HTML document. Keep code self-contained. "
            "Do not include gambling, betting, weapons, dangerous or age-restricted services, AI chatbot products, "
            "bot-creator platforms, or group bots. Do not include secrets, API tokens, or credential collection. "
            "Use accessible mobile-first layouts. If the request lacks key requirements, ask clarifying questions "
            "in the normal AI conversation instead of generating an incomplete site."
        )
    }]
    for item in history:
        if item.role == "assistant" and item.content.startswith("Your request has been saved."):
            continue
        messages.append({"role": item.role, "content": item.content})
    messages.append({"role": "user", "content": "Build and publish the website now using the agreed project requirements. " + prompt})
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"),
            "messages": messages,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        },
        timeout=90,
    )
    if response.status_code == 429:
        return None, "rate_limited"
    response.raise_for_status()
    choices = response.json().get("choices") or []
    if not choices:
        return None, "empty_response"
    try:
        generated = json.loads(choices[0]["message"]["content"])
    except (ValueError, TypeError):
        return None, "invalid_generated_output"
    if not isinstance(generated, dict) or not str(generated.get("html", "")).strip():
        return None, "invalid_generated_output"
    if ai_request_is_restricted(json.dumps(generated, ensure_ascii=False)):
        return None, "restricted_output"
    validation_error = validate_generated_website(generated)
    if validation_error:
        return None, validation_error
    return {
        "title": str(generated.get("title") or project.name)[:180],
        "html": str(generated.get("html", ""))[:1000000],
        "css": str(generated.get("css", ""))[:300000],
        "js": str(generated.get("js", ""))[:300000],
    }, None


def configure_miniapp_menu_button(project, url):
    if project.project_type != "mini_app" or not project.bot_id:
        return None
    bot = CreatedBot.query.filter_by(id=project.bot_id, owner_id=project.user_id, deleted=False).first()
    if not bot:
        return False
    try:
        telegram_request("setChatMenuButton", token=decrypt_token(bot.encrypted_token), payload={
            "menu_button": {
                "type": "web_app",
                "text": "Open App",
                "web_app": {"url": url},
            }
        })
        return True
    except Exception:
        app.logger.warning("Mini App menu button setup failed for project_id=%s", project.id)
        return False


def publish_generated_website(project, owner_id, generated, public_base_url):
    slug = secrets.token_hex(7)
    published = PublishedApp(
        project_id=project.id,
        owner_id=owner_id,
        slug=slug,
        title=generated["title"],
        html_content=generated["html"],
        css_content=generated["css"],
        js_content=generated["js"],
        published=True,
    )
    db.session.add(published)
    db.session.add(AIProjectArtifact(project_id=project.id, file_name="index.html", language="html", content=generated["html"]))
    db.session.add(AIProjectArtifact(project_id=project.id, file_name="style.css", language="css", content=generated["css"]))
    db.session.add(AIProjectArtifact(project_id=project.id, file_name="app.js", language="javascript", content=generated["js"]))
    project.name = generated["title"]
    project.status = "published"
    project.updated_at = utcnow()
    db.session.flush()
    return public_base_url.rstrip("/") + "/p/" + slug


@app.get("/p/<slug>")
def published_website(slug):
    published = PublishedApp.query.filter_by(slug=slug, published=True).first()
    if not published:
        return jsonify({"ok": False, "error": "Published website not found."}), 404
    document = published.html_content
    css = "<style>" + published.css_content.replace("</style", "<\\/style") + "</style>"
    js = "<script>" + published.js_content.replace("</script", "<\\/script") + "</script>"
    if "</head>" in document.lower():
        position = document.lower().find("</head>")
        document = document[:position] + css + document[position:]
    else:
        document = css + document
    if "</body>" in document.lower():
        position = document.lower().rfind("</body>")
        document = document[:position] + js + document[position:]
    else:
        document += js
    wrapped = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>" + html_escape(published.title) + "</title>"
        "<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}"
        "iframe{width:100%;height:100%;border:0}</style></head><body>"
        "<iframe title='" + html_escape(published.title) + "' sandbox='allow-scripts allow-forms allow-popups' "
        "srcdoc=\"" + html_escape(document, quote=True) + "\"></iframe></body></html>"
    )
    response = Response(wrapped, mimetype="text/html")
    response.headers["Content-Security-Policy"] = "default-src 'none'; script-src 'unsafe-inline' https:; style-src 'unsafe-inline' https:; img-src https: data:; font-src https: data:; connect-src https:; frame-src 'self'; form-action https:;"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.post("/api/ai/projects/<int:project_id>/build-bot")
@require_user
def build_ai_telegram_bot(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    if project.project_type != "telegram_bot":
        return jsonify({"ok": False, "error": "This action is only for Telegram bot projects."}), 400
    if not project.bot_id:
        return jsonify({"ok": False, "error": "Connect the BotFather token securely before building the bot."}), 400
    data = request.get_json(silent=True) or {}
    prompt = str(data.get("prompt", "")).strip() or "Build the bot from the saved project conversation."
    if ai_request_is_restricted(prompt):
        return jsonify({"ok": False, "error": "BOT WORLD AI cannot build that type of bot."}), 400
    try:
        generated, error_code = groq_generate_bot_config(project, prompt)
    except requests.RequestException:
        generated, error_code = None, "temporary_failure"
    if error_code == "restricted_output":
        return jsonify({"ok": False, "error": "The generated configuration did not pass BOT WORLD's safety checks. Please revise the project request."}), 422
    if error_code:
        create_or_queue_ai_job(user, project, prompt, job_type="bot_build")
        project.status = "queued"
        db.session.commit()
        return jsonify({"ok": True, "queued": True, "message": "Bot build saved. It will resume automatically when AI capacity is available."}), 202
    try:
        bot = apply_generated_bot_config(project, user.id, generated)
    except (ValueError, InvalidOperation, TypeError):
        return jsonify({"ok": False, "error": "The requested configuration could not be safely applied. Add more detail and try again."}), 422
    message = f"Your bot @{bot.username} has been configured. Open it and send /start to test the new setup."
    db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=message))
    db.session.commit()
    return jsonify({"ok": True, "message": message, "bot_username": bot.username})


@app.post("/api/ai/projects/<int:project_id>/build")
@require_user
def build_ai_website(user, project_id):
    project = AIProject.query.filter_by(id=project_id, user_id=user.id).first()
    if not project:
        return jsonify({"ok": False, "error": "Project not found."}), 404
    if project.project_type not in ("website", "mini_app"):
        return jsonify({"ok": False, "error": "Website publishing is for website and Mini App projects. Telegram bot projects use the bot connection workflow."}), 400
    data = request.get_json(silent=True) or {}
    prompt = str(data.get("prompt", "")).strip()
    if contains_telegram_bot_token(prompt):
        return jsonify({"ok": False, "error": "For security, do not paste bot tokens into project prompts. Use the secure Connect Bot Token field."}), 400
    if prompt and ai_request_is_restricted(prompt):
        return jsonify({"ok": False, "error": "BOT WORLD AI cannot publish that type of project."}), 400
    build_prompt = prompt or "Build the complete website from the saved project conversation."
    try:
        generated, error_code = groq_generate_website(project, build_prompt)
    except requests.RequestException:
        generated, error_code = None, "temporary_failure"
    if error_code == "restricted_output":
        return jsonify({"ok": False, "error": "The generated website did not pass BOT WORLD's safety checks. Please revise the project request."}), 422
    if error_code:
        create_or_queue_ai_job(
            user,
            project,
            build_prompt,
            job_type="website_build",
            public_base_url=(os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/") or request.host_url.rstrip("/")),
        )
        project.status = "queued"
        db.session.commit()
        return jsonify({"ok": True, "queued": True, "message": "Website build saved. It will resume automatically when AI capacity is available."}), 202
    public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/") or request.host_url.rstrip("/")
    url = publish_generated_website(project, user.id, generated, public_base_url)
    menu_button_configured = configure_miniapp_menu_button(project, url)
    publish_message = "Your website has been published: " + url
    if project.project_type == "mini_app" and menu_button_configured is False:
        publish_message += "\nThe Mini App is live, but Telegram's menu button was not configured. Check the bot's domain settings in BotFather and set the Web App URL manually."
    db.session.add(AIProjectMessage(project_id=project.id, role="assistant", content=publish_message))
    db.session.commit()
    return jsonify({"ok": True, "queued": False, "url": url, "title": generated["title"], "miniapp_button_configured": menu_button_configured})


# --------------------------------------------------
# SUPPORT
# --------------------------------------------------

@app.get("/api/support")
@require_user
def support_history(user):
    messages = SupportMessage.query.filter_by(
        user_id=user.id,
        bot_id=None
    ).order_by(SupportMessage.created_at.asc()).all()
    return jsonify({
        "ok": True,
        "messages": [{
            "id": item.id,
            "message": item.message,
            "reply": item.reply,
            "created_at": item.created_at.isoformat()
        } for item in messages]
    })


@app.post("/api/support")
@require_user
def send_support_message(user):
    data = request.get_json(silent=True) or {}
    message = str(data.get("message", "")).strip()

    if not message or len(message) > 4000:
        return jsonify({
            "ok": False,
            "error": "Enter a message of up to 4000 characters."
        }), 400

    support_message = SupportMessage(
        user_id=user.id,
        message=message
    )

    db.session.add(support_message)
    db.session.commit()
    if int(OWNER_ID or 0) > 0:
        try:
            telegram_request(
                "sendMessage",
                payload={
                    "chat_id": int(OWNER_ID),
                    "text": f"💬 New BOT WORLD support message #{support_message.id}\nSpecial ID: {user.special_id}\nTelegram ID: {user.telegram_id}\n\n{message[:3000]}",
                    "reply_markup": {
                        "inline_keyboard": [[{
                            "text": "Reply",
                            "callback_data": f"owner_support_reply_{support_message.id}",
                        }]]
                    },
                },
            )
        except Exception:
            app.logger.warning("Could not notify platform owner about support message id=%s", support_message.id)

    return jsonify({
        "ok": True,
        "message": "Your message has been sent to Botworld Support."
    })


# --------------------------------------------------
# OWNER API
# --------------------------------------------------

def is_owner(user):
    return bool(OWNER_ID) and str(user.telegram_id) == OWNER_ID


@app.get("/api/owner/messages")
@require_user
def owner_messages(user):
    if not is_owner(user):
        return jsonify({"ok": False, "error": "Access denied."}), 403

    messages = SupportMessage.query.filter_by(
        bot_id=None
    ).order_by(SupportMessage.created_at.desc()).limit(100).all()

    return jsonify({
        "ok": True,
        "messages": [{
            "id": message.id,
            "user_id": message.user_id,
            "message": message.message,
            "reply": message.reply,
            "is_read": message.is_read,
            "created_at": message.created_at.isoformat()
        } for message in messages]
    })


@app.post("/api/owner/messages/<int:message_id>/reply")
@require_user
def owner_reply(user, message_id):
    if not is_owner(user):
        return jsonify({"ok": False, "error": "Access denied."}), 403

    data = request.get_json(silent=True) or {}
    reply = str(data.get("reply", "")).strip()

    if not reply or len(reply) > 4000:
        return jsonify({"ok": False, "error": "Invalid reply."}), 400

    message = db.session.get(SupportMessage, message_id)

    if not message or message.bot_id is not None:
        return jsonify({"ok": False, "error": "Message not found."}), 404

    message.reply = reply
    message.is_read = True
    db.session.commit()

    recipient = db.session.get(User, message.user_id)
    notified = False
    if recipient:
        try:
            telegram_request("sendMessage", payload={
                "chat_id": recipient.telegram_id,
                "text": "💬 BOT WORLD SUPPORT REPLY\\n\\n" + reply
            })
            notified = True
        except Exception:
            # Keep the saved reply even if Telegram delivery is temporarily unavailable.
            notified = False

    return jsonify({
        "ok": True,
        "message": "Reply saved.",
        "notified": notified
    })



def configure_created_bot_webhook(bot, token):
    base_url = os.getenv("WEBHOOK_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        bot.active = False
        db.session.commit()
        return False
    config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
    if not config:
        config = BotConfiguration(bot_id=bot.id, settings={})
        db.session.add(config)
        db.session.flush()
    settings = dict(config.settings or {})
    secret = settings.get("webhook_secret") or secrets.token_urlsafe(32)
    settings["webhook_secret"] = secret
    config.settings = settings
    bot.active = False
    db.session.commit()
    telegram_request(
        "setWebhook",
        token=token,
        payload={
            "url": f"{base_url}/webhook/{bot.id}",
            "secret_token": secret,
            "allowed_updates": ["message", "callback_query"],
            "drop_pending_updates": False,
        },
    )
    bot.active = True
    db.session.commit()
    return True


def created_bot_api(bot, method, payload=None):
    return telegram_request(
        method,
        token=decrypt_token(bot.encrypted_token),
        payload=payload or {},
    )



def is_created_bot_admin(bot, telegram_id):
    if int(telegram_id) == int(bot.owner.telegram_id):
        return True
    return BotAdmin.query.filter_by(bot_id=bot.id, telegram_id=int(telegram_id)).first() is not None


def created_bot_owner_panel():
    return {"inline_keyboard": [
        [{"text": "💰 Balance", "callback_data": "created_admin:balance"}],
        [{"text": "⚙️ Earning Settings", "callback_data": "created_admin:earning"}],
        [{"text": "💸 Withdrawal Settings", "callback_data": "created_admin:withdrawal"}],
        [{"text": "📢 Channel Settings", "callback_data": "created_admin:channels"}],
        [{"text": "🛡 Admin Management", "callback_data": "created_admin:admins"}],
        [{"text": "🔧 Configuration", "callback_data": "created_admin:configuration"}],
        [{"text": "📋 Tasks Settings", "callback_data": "created_admin:tasks"}],
        [{"text": "📊 Statistics", "callback_data": "created_admin:statistics"}],
        [{"text": "📣 Broadcast", "callback_data": "created_admin:broadcast"}],
        [{"text": "🖼 Photo Settings", "callback_data": "created_admin:photo_settings"}],
        [{"text": "🟢 Status Settings", "callback_data": "created_admin:status"}],
    ]}


def created_bot_status_panel():
    return {"inline_keyboard": [
        [{"text": "▶️ Start Bot", "callback_data": "created_admin:start"}],
        [{"text": "⏹ Stop Bot", "callback_data": "created_admin:stop"}],
        [{"text": "🧹 Clear All History", "callback_data": "created_admin:clear"}],
        [{"text": "🔐 Turn On Verification", "callback_data": "created_admin:verify_on"}],
        [{"text": "🔓 Turn Off Verification", "callback_data": "created_admin:verify_off"}],
        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
    ]}


def created_bot_menu(bot):
    config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
    settings = config.settings if config and isinstance(config.settings, dict) else {}
    keyboard = [
        [{"text": "👤 Account"}, {"text": "👥 Invite"}],
        [{"text": "📋 Tasks"}, {"text": "🎁 Bonus"}],
        [{"text": "🎟 Gift Code"}, {"text": "💸 Withdraw"}],
        [{"text": "💬 Support"}, {"text": "📊 Statistics"}],
        [{"text": "✉️ Owner's Chat"}, {"text": "🔄 Refresh"}],
    ]
    custom = settings.get("custom_menu", [])
    for index in range(0, len(custom), 2):
        row = [{"text": item["label"]} for item in custom[index:index + 2] if item.get("label")]
        if row:
            keyboard.append(row)
    return {"keyboard": keyboard, "resize_keyboard": True}


def attach_pending_referral(bot, person):
    key = f"bot_referral_pending:{bot.id}:{person.telegram_id}"
    row = AppSetting.query.filter_by(key=key).first()
    if not row:
        return
    try:
        referrer_id = int(row.value)
    except (TypeError, ValueError):
        db.session.delete(row)
        return
    if referrer_id != person.telegram_id and not person.referred_by:
        referrer = BotMember.query.filter_by(bot_id=bot.id, telegram_id=referrer_id, verified=True).first()
        if referrer:
            person.referred_by = referrer_id
    db.session.delete(row)


def telegram_channel_chat_id(channel):
    value = str(channel or "").strip()
    if value.startswith("https://t.me/"):
        path = value.split("https://t.me/", 1)[1].split("?", 1)[0].strip("/")
        if not path or path.startswith("+") or path.startswith("joinchat/"):
            raise ValueError("A public channel username is required.")
        return "@" + path.split("/", 1)[0].lstrip("@")
    if value.startswith("@") or value.isdigit() or value.startswith("-100"):
        return value
    raise ValueError("A public channel username is required.")


def created_bot_missing_channels(bot, telegram_id, settings):
    # BOT WORLD's developer channel remains a platform requirement. Premium
    # creators are exempt from additional owner-configured force-join channels.
    required_channels = [] if (bot.owner and bot.owner.is_premium) else settings.get("required_channels", [])
    channels = ["@Elior_updates"] + [
        channel for channel in required_channels
        if channel not in ("@Elior_updates", "https://t.me/Elior_updates")
    ]
    missing = []
    for channel in channels:
        try:
            payload = {"chat_id": telegram_channel_chat_id(channel), "user_id": int(telegram_id)}
            if channel == "@Elior_updates":
                member = telegram_request("getChatMember", payload=payload)
            else:
                member = created_bot_api(bot, "getChatMember", payload)
            if member.get("status") in ("left", "kicked") or (member.get("status") == "restricted" and not member.get("is_member", False)):
                missing.append(channel)
        except Exception:
            missing.append(channel)
    return missing


def created_bot_join_keyboard(channels, settings=None):
    rows = []
    for channel in channels:
        username = channel.lstrip("@")
        url = channel if channel.startswith("https://t.me/") else f"https://t.me/{username}"
        rows.append([{"text": f"Join {username}", "url": url}])
    for index, link in enumerate((settings or {}).get("whatsapp_channels", []), start=1):
        rows.append([{"text": f"WhatsApp Channel {index}", "url": link}])
    rows.append([{"text": "✅ I've Joined", "callback_data": "created_verify"}])
    return {"inline_keyboard": rows}


def created_bot_send_photo(bot, chat_id, photo, caption=None, reply_markup=None):
    payload = {"chat_id": chat_id, "photo": photo}
    if caption:
        payload["caption"] = caption[:1000]
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return created_bot_api(bot, "sendPhoto", payload)


def created_bot_send(bot, chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return created_bot_api(bot, "sendMessage", payload)


@app.after_request
def mark_created_bot_update_processed(response):
    record_id = getattr(g, "bot_update_record_id", None)
    if record_id:
        try:
            record = db.session.get(BotProcessedUpdate, record_id)
            if record:
                record.status = "completed" if 200 <= response.status_code < 400 else "failed"
                record.processed_at = utcnow()
                db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.warning("Could not finalize a processed Telegram update.")
    return response


@app.post("/webhook/<int:bot_id>")
def created_bot_webhook(bot_id):
    bot = db.session.get(CreatedBot, bot_id)
    if not bot or bot.deleted or not bot.active:
        return jsonify({"ok": False}), 404
    config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
    settings = config.settings if config and isinstance(config.settings, dict) else {}
    expected = settings.get("webhook_secret", "")
    received = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected or not hmac.compare_digest(expected, received):
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")
    if update_id is not None:
        existing_update = BotProcessedUpdate.query.filter_by(bot_id=bot.id, update_id=int(update_id)).first()
        if existing_update and existing_update.status == "completed":
            return jsonify({"ok": True, "duplicate": True})
        if existing_update and existing_update.status == "processing":
            created_at = existing_update.created_at
            if created_at and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if created_at and (utcnow() - created_at).total_seconds() < 300:
                return jsonify({"ok": False, "retry": True}), 503
        if existing_update:
            existing_update.status = "processing"
            existing_update.created_at = utcnow()
            existing_update.processed_at = None
            g.bot_update_record_id = existing_update.id
        else:
            existing_update = BotProcessedUpdate(bot_id=bot.id, update_id=int(update_id), status="processing")
            db.session.add(existing_update)
            db.session.flush()
            g.bot_update_record_id = existing_update.id
        db.session.commit()
    try:
        callback = update.get("callback_query")
        message = update.get("message")
        if callback:
            callback_id = callback.get("id")
            data = callback.get("data", "")
            actor = callback.get("from", {})
            chat_id = (callback.get("message") or {}).get("chat", {}).get("id")
            if data.startswith("created_support_reply:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                target_id = int(data.split(":", 1)[1])
                config.settings = dict(config.settings or {})
                config.settings["admin_state"] = {"type": "support_reply", "target_id": target_id}
                db.session.commit()
                created_bot_send(bot, chat_id, f"Send the reply to Telegram user {target_id}.")
                return jsonify({"ok": True})
            if data.startswith("task_done:"):
                try:
                    task_id = int(data.split(":", 1)[1])
                except ValueError:
                    return jsonify({"ok": True})
                task = BotTask.query.filter_by(id=task_id, bot_id=bot.id, active=True).first()
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"]), verified=True).first()
                if not task or not person:
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Task is unavailable.", "show_alert": True})
                    return jsonify({"ok": True})
                completed = BotTaskCompletion.query.filter_by(bot_id=bot.id, task_id=task.id, telegram_id=person.telegram_id).first()
                if completed:
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "You already completed this task.", "show_alert": True})
                    return jsonify({"ok": True})
                config_settings = config.settings if config and isinstance(config.settings, dict) else {}
                if task.task_type == "channel" and config_settings.get("auto_verify_channels") and bot.owner.is_premium:
                    channel = task.link.strip()
                    if channel.startswith("https://t.me/"):
                        channel = "@" + channel.rsplit("/", 1)[-1].split("?", 1)[0]
                    try:
                        bot_member_status = created_bot_api(bot, "getChatMember", {"chat_id": channel, "user_id": bot.bot_id})
                        if bot_member_status.get("status") not in ("administrator", "creator"):
                            telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Auto Verify requires this bot to be an admin in that channel.", "show_alert": True})
                            return jsonify({"ok": True})
                        joined = created_bot_api(bot, "getChatMember", {"chat_id": channel, "user_id": person.telegram_id})
                        if joined.get("status") in ("left", "kicked"):
                            telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Join the channel before verifying.", "show_alert": True})
                            return jsonify({"ok": True})
                    except Exception:
                        telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Channel verification is unavailable. Check the bot's channel admin access.", "show_alert": True})
                        return jsonify({"ok": True})
                completion = BotTaskCompletion(bot_id=bot.id, task_id=task.id, telegram_id=person.telegram_id, reward=task.reward)
                person.balance = (person.balance or Decimal("0")) + task.reward
                db.session.add(completion)
                db.session.commit()
                created_bot_send(bot, chat_id, f"{task.success_message}\nReward added: {task.reward}")
                telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Task completed."})
                return jsonify({"ok": True})
            if data.startswith("gift_deactivate:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                gift_id = int(data.split(":", 1)[1])
                gift = BotGiftCode.query.filter_by(id=gift_id, bot_id=bot.id).first()
                if gift:
                    gift.active = False
                    db.session.commit()
                created_bot_send(bot, chat_id, "Gift code deactivated.")
                return jsonify({"ok": True})
            if data.startswith("channel_remove_index:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                _, key, index_text = data.split(":", 2)
                if key not in ("required_channels", "payment_channels", "whatsapp_channels"):
                    return jsonify({"ok": True})
                channels = list(settings.get(key, []))
                index = int(index_text)
                if 0 <= index < len(channels):
                    channels.pop(index)
                    settings[key] = channels
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Channel removed.")
                return jsonify({"ok": True})
            if data.startswith("channel_remove:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                _, key, channel = data.split(":", 2)
                if key not in ("required_channels", "payment_channels", "whatsapp_channels"):
                    return jsonify({"ok": True})
                settings = dict(config.settings or {})
                channels = settings.get(key, [])
                settings[key] = [item for item in channels if item != channel]
                config.settings = settings
                db.session.commit()
                created_bot_send(bot, chat_id, "Channel removed.", {"inline_keyboard": [[{"text": "Back to Channel Settings", "callback_data": "created_admin:channels"}]]})
                return jsonify({"ok": True})
            if data.startswith("withdrawal_approve:") or data.startswith("withdrawal_reject:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                request_id = int(data.split(":", 1)[1])
                withdrawal = BotWithdrawal.query.filter_by(id=request_id, bot_id=bot.id, status="pending").first()
                if not withdrawal:
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "This request has already been processed.", "show_alert": True})
                    return jsonify({"ok": True})
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=withdrawal.telegram_id).first()
                if data.startswith("withdrawal_approve:"):
                    withdrawal.status = "approved"
                    result_text = "Your withdrawal request has been approved."
                else:
                    withdrawal.status = "rejected"
                    if person:
                        person.balance = Decimal(str(person.balance or "0")) + withdrawal.amount
                    result_text = "Your withdrawal request was rejected. The amount has been returned to your balance."
                db.session.commit()
                if person:
                    try:
                        created_bot_send(bot, person.telegram_id, result_text)
                    except Exception:
                        pass
                created_bot_send(bot, chat_id, f"Withdrawal #{request_id} marked {withdrawal.status}.")
                telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Updated."})
                return jsonify({"ok": True})
            if data.startswith("task_remove:"):
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    return jsonify({"ok": True})
                task_id = int(data.split(":", 1)[1])
                task = BotTask.query.filter_by(id=task_id, bot_id=bot.id).first()
                if task:
                    BotTaskCompletion.query.filter_by(bot_id=bot.id, task_id=task.id).delete(synchronize_session=False)
                    db.session.delete(task)
                    db.session.commit()
                created_bot_send(bot, chat_id, "Task removed.", {"inline_keyboard": [[{"text": "Back to Tasks Settings", "callback_data": "created_admin:tasks"}]]})
                return jsonify({"ok": True})
            if data.startswith("created_admin:"):
                action = data.split(":", 1)[1]
                if not is_created_bot_admin(bot, actor.get("id", 0)):
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Owner access only.", "show_alert": True})
                    return jsonify({"ok": True})
                config.settings = dict(config.settings or {})
                settings = config.settings
                if action == "home":
                    created_bot_send(bot, chat_id, "👑 BOT OWNER PANEL", created_bot_owner_panel())
                elif action == "status":
                    created_bot_send(bot, chat_id, "📊 STATUS SETTINGS", created_bot_status_panel())
                elif action == "start":
                    settings["paused"] = False
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Bot started. The webhook is active.")
                elif action == "stop":
                    settings["paused"] = True
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Bot stopped for users. The owner can still open /admin to start it again.")
                elif action == "clear":
                    created_bot_send(bot, chat_id, "Clear all history for this bot? This resets its users and settings, but keeps the connected bot token.", {"inline_keyboard": [
                        [{"text": "Yes, clear all history", "callback_data": "created_admin:clear_yes"}],
                        [{"text": "No, go back", "callback_data": "created_admin:status"}],
                    ]})
                elif action == "clear_yes":
                    BotMember.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotDevice.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotReferralReward.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotProcessedUpdate.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotAdmin.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotTaskCompletion.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotTask.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotGiftCode.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    BotWithdrawal.query.filter_by(bot_id=bot.id).delete(synchronize_session=False)
                    AppSetting.query.filter(
                        db.or_(
                            AppSetting.key.like(f"bot_user_state:{bot.id}:%"),
                            AppSetting.key.like(f"bot_referral_pending:{bot.id}:%"),
                        )
                    ).delete(synchronize_session=False)
                    config.settings = {"webhook_secret": settings.get("webhook_secret")}
                    db.session.commit()
                    created_bot_send(bot, chat_id, "All history for this bot has been cleared. The bot remains connected.")
                elif action == "verify_on":
                    settings["device_verification"] = True
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Verification is marked ON. Device-level enforcement requires the Telegram Mini App device registration flow, which is being integrated separately.")
                elif action == "verify_off":
                    settings["device_verification"] = False
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Verification is OFF for new registrations.")
                elif action == "balance":
                    count = BotMember.query.filter_by(bot_id=bot.id, verified=True).count()
                    created_bot_send(bot, chat_id, f"💰 BALANCE OVERVIEW\n\nRegistered users: {count}\nBot owner: {bot.owner.special_id}")
                elif action == "admins":
                    admins = BotAdmin.query.filter_by(bot_id=bot.id).all()
                    rows = [
                        [{"text": "➕ Add Admin", "callback_data": "created_admin:admin_add"}],
                        [{"text": "➖ Remove Admin", "callback_data": "created_admin:admin_remove"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]
                    created_bot_send(bot, chat_id, "🛡 ADMIN MANAGEMENT\\n\\n" + "\\n".join(f"Admin Telegram ID: {item.telegram_id}" for item in admins), {"inline_keyboard": rows})
                elif action == "admin_add":
                    settings["admin_state"] = {"type": "admin_add"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the Telegram ID of the person to add as an admin.")
                elif action == "admin_remove":
                    admins = BotAdmin.query.filter_by(bot_id=bot.id).all()
                    rows = [[{"text": f"Remove {item.telegram_id}", "callback_data": f"created_admin:admin_remove_{item.telegram_id}"}] for item in admins]
                    rows.append([{"text": "⬅️ Back", "callback_data": "created_admin:admins"}])
                    created_bot_send(bot, chat_id, "Choose an admin to remove.", {"inline_keyboard": rows})
                elif action.startswith("admin_remove_"):
                    target_id = int(action.rsplit("_", 1)[1])
                    BotAdmin.query.filter_by(bot_id=bot.id, telegram_id=target_id).delete(synchronize_session=False)
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Admin removed.", {"inline_keyboard": [[{"text": "Back to Admin Management", "callback_data": "created_admin:admins"}]]})
                elif action == "tasks":
                    created_bot_send(bot, chat_id, "📋 TASKS SETTINGS", {"inline_keyboard": [
                        [{"text": "➕ Add Task", "callback_data": "created_admin:task_add"}],
                        [{"text": "📂 View / Remove Tasks", "callback_data": "created_admin:task_list"}],
                        [{"text": "🔢 Required Tasks Before Withdrawal", "callback_data": "created_admin:task_required"}],
                        [{"text": "⭐ Telegram Channel Auto Verify", "callback_data": "created_admin:task_auto_verify"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action == "task_add":
                    settings["admin_state"] = {"type": "task_add", "step": "title", "data": {}}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the task title.")
                elif action == "task_required":
                    settings["admin_state"] = {"type": "task_required", "step": "count", "data": {}}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the number of completed tasks required before withdrawal (0 or more).")
                elif action == "task_list":
                    tasks = BotTask.query.filter_by(bot_id=bot.id, active=True).order_by(BotTask.id.asc()).all()
                    if not tasks:
                        created_bot_send(bot, chat_id, "No tasks have been added yet.", {"inline_keyboard": [[{"text": "⬅️ Back", "callback_data": "created_admin:tasks"}]]})
                    else:
                        for task in tasks:
                            created_bot_send(bot, chat_id, f"{task.title}\nReward: {task.reward}\n{task.description}", {"inline_keyboard": [[{"text": "🗑 Remove Task", "callback_data": f"task_remove:{task.id}"}]]})
                elif action == "earning":
                    created_bot_send(bot, chat_id, "⚙️ EARNING SETTINGS\nCurrency is selected by the platform. Current currency: " + str(settings.get("currency") or os.getenv("DEFAULT_CURRENCY", "NGN")), {"inline_keyboard": [
                        [{"text": "Referral Reward", "callback_data": "created_admin:earning_referral"}],
                        [{"text": "Daily Bonus", "callback_data": "created_admin:earning_bonus"}],
                        [{"text": "Minimum Withdrawal", "callback_data": "created_admin:earning_min"}],
                        [{"text": "Maximum Withdrawal", "callback_data": "created_admin:earning_max"}],
                        [{"text": "Add Balance", "callback_data": "created_admin:balance_add"}],
                        [{"text": "Deduct Balance", "callback_data": "created_admin:balance_deduct"}],
                        [{"text": "🎟 Create Gift Code", "callback_data": "created_admin:gift_create"}],
                        [{"text": "📂 View Gift Codes", "callback_data": "created_admin:gift_list"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action in ("earning_referral", "earning_bonus", "earning_min", "earning_max"):
                    setting_keys = {
                        "earning_referral": ("referral_reward", "Send the referral reward amount."),
                        "earning_bonus": ("daily_bonus", "Send the daily bonus amount."),
                        "earning_min": ("minimum_withdrawal", "Send the minimum withdrawal amount."),
                        "earning_max": ("maximum_withdrawal", "Send the maximum withdrawal amount."),
                    }
                    setting_key, prompt = setting_keys[action]
                    settings["admin_state"] = {"type": "set_number", "key": setting_key}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, prompt + " Use 0 to disable.")
                elif action in ("balance_add", "balance_deduct"):
                    settings["admin_state"] = {"type": "balance_adjust", "operation": "add" if action == "balance_add" else "deduct", "step": "telegram_id"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the user's Telegram ID.")
                elif action == "gift_create":
                    settings["admin_state"] = {"type": "gift_create", "step": "code", "data": {}}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send a new gift code (3–40 letters, numbers, _ or -).")
                elif action == "gift_list":
                    gifts = BotGiftCode.query.filter_by(bot_id=bot.id, active=True).order_by(BotGiftCode.id.desc()).all()
                    if not gifts:
                        created_bot_send(bot, chat_id, "No active gift codes.")
                    else:
                        for gift in gifts:
                            created_bot_send(bot, chat_id, f"🎟 {gift.code}\nValue: {gift.amount}\nUses: {gift.uses}/{gift.max_uses}", {"inline_keyboard": [[{"text": "Deactivate", "callback_data": f"gift_deactivate:{gift.id}"}]]})
                elif action == "task_auto_verify":
                    if not bot.owner.is_premium:
                        created_bot_send(bot, chat_id, "Premium is required for Telegram channel Auto Verify.")
                    else:
                        settings["auto_verify_channels"] = not bool(settings.get("auto_verify_channels"))
                        config.settings = settings
                        db.session.commit()
                        created_bot_send(bot, chat_id, "Telegram channel Auto Verify is now " + ("ON" if settings["auto_verify_channels"] else "OFF") + ". The bot must be an administrator in each channel.")
                elif action == "withdrawal":
                    created_bot_send(bot, chat_id, "💸 WITHDRAWAL SETTINGS", {"inline_keyboard": [
                        [{"text": "Set Minimum", "callback_data": "created_admin:earning_min"}],
                        [{"text": "Set Maximum", "callback_data": "created_admin:earning_max"}],
                        [{"text": "View Pending Requests", "callback_data": "created_admin:withdrawal_pending"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action == "withdrawal_pending":
                    pending_requests = BotWithdrawal.query.filter_by(bot_id=bot.id, status="pending").order_by(BotWithdrawal.created_at.asc()).limit(30).all()
                    if not pending_requests:
                        created_bot_send(bot, chat_id, "There are no pending withdrawal requests.", {"inline_keyboard": [[{"text": "⬅️ Back", "callback_data": "created_admin:withdrawal"}]]})
                    else:
                        for item in pending_requests:
                            created_bot_send(bot, chat_id, f"💸 Withdrawal #{item.id}\nUser: {item.telegram_id}\nAmount: {item.amount} {item.currency}\nDetails: {item.details[:700]}", {"inline_keyboard": [
                                [{"text": "Approve", "callback_data": f"withdrawal_approve:{item.id}"}],
                                [{"text": "Reject", "callback_data": f"withdrawal_reject:{item.id}"}],
                            ]})
                elif action == "channels":
                    created_bot_send(bot, chat_id, "📢 CHANNEL SETTINGS", {"inline_keyboard": [
                        [{"text": "➕ Add Required-Join Channel", "callback_data": "created_admin:channel_add_required"}],
                        [{"text": "📂 View Required Channels", "callback_data": "created_admin:channel_list_required"}],
                        [{"text": "➕ Add Payment Channel", "callback_data": "created_admin:channel_add_payment"}],
                        [{"text": "📂 View Payment Channels", "callback_data": "created_admin:channel_list_payment"}],
                        [{"text": "➕ Add WhatsApp Channel", "callback_data": "created_admin:channel_add_whatsapp"}],
                        [{"text": "📂 View WhatsApp Channels", "callback_data": "created_admin:channel_list_whatsapp"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action == "channel_add_whatsapp":
                    settings["admin_state"] = {"type": "whatsapp_channel_add"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the WhatsApp channel or invite link beginning with https://whatsapp.com/channel/ or https://chat.whatsapp.com/.")
                elif action in ("channel_add_required", "channel_add_payment"):
                    settings["admin_state"] = {"type": "channel_add", "kind": "required" if action.endswith("required") else "payment"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the public channel username (for example @channelname) or its t.me link. The bot must be an administrator in that channel.")
                elif action in ("channel_list_required", "channel_list_payment", "channel_list_whatsapp"):
                    key = "required_channels" if action.endswith("required") else "whatsapp_channels" if action.endswith("whatsapp") else "payment_channels"
                    channels = settings.get(key, [])
                    if not channels:
                        created_bot_send(bot, chat_id, "No channels have been added.", {"inline_keyboard": [[{"text": "⬅️ Back", "callback_data": "created_admin:channels"}]]})
                    else:
                        for channel_index, channel in enumerate(channels):
                            created_bot_send(bot, chat_id, channel, {"inline_keyboard": [[{"text": "🗑 Remove", "callback_data": f"channel_remove_index:{key}:{channel_index}"}]]})
                elif action == "photo_settings":
                    created_bot_send(bot, chat_id, "🖼 PHOTO SETTINGS", {"inline_keyboard": [
                        [{"text": "Set Welcome Photo", "callback_data": "created_admin:photo_set_welcome"}],
                        [{"text": "Remove Welcome Photo", "callback_data": "created_admin:photo_remove_welcome"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action == "photo_set_welcome":
                    settings["admin_state"] = {"type": "photo_welcome"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the photo you want to use as the bot's welcome image.")
                elif action == "photo_remove_welcome":
                    settings.pop("welcome_photo_file_id", None)
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Welcome photo removed.")
                elif action == "configuration":
                    created_bot_send(bot, chat_id, "🔧 CONFIGURATION", {"inline_keyboard": [
                        [{"text": "✏️ Set Welcome Message", "callback_data": "created_admin:config_welcome"}],
                        [{"text": "♻️ Reset Welcome Message", "callback_data": "created_admin:config_reset_welcome"}],
                        [{"text": "⬅️ Back", "callback_data": "created_admin:home"}],
                    ]})
                elif action == "config_welcome":
                    settings["admin_state"] = {"type": "config_welcome"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the new welcome message. It will be shown after a user passes the required checks.")
                elif action == "config_reset_welcome":
                    settings.pop("welcome_message", None)
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Welcome message reset to the default.")
                elif action == "statistics":
                    total_users = BotMember.query.filter_by(bot_id=bot.id, verified=True).count()
                    task_count = BotTask.query.filter_by(bot_id=bot.id, active=True).count()
                    pending_withdrawals = BotWithdrawal.query.filter_by(bot_id=bot.id, status="pending").count()
                    approved_withdrawals = BotWithdrawal.query.filter_by(bot_id=bot.id, status="approved").count()
                    stats_text = f"📊 BOT STATISTICS\n\nRegistered Users: {total_users}\nActive Tasks: {task_count}\nPending Withdrawals: {pending_withdrawals}\nApproved Withdrawals: {approved_withdrawals}"
                    stats_markup = {"inline_keyboard": [[{"text": "⚙️ Customize Statistics", "callback_data": "created_admin:stats_settings"}], [{"text": "⬅️ Back", "callback_data": "created_admin:home"}]]} if bot.owner and bot.owner.is_premium else {"inline_keyboard": [[{"text": "⬅️ Back", "callback_data": "created_admin:home"}]]}
                    created_bot_send(bot, chat_id, stats_text, stats_markup)
                elif action == "stats_settings":
                    if not bot.owner or not bot.owner.is_premium:
                        created_bot_send(bot, chat_id, "Customizable statistics is a Premium feature.")
                    else:
                        metrics = settings.get("statistics_metrics", ["users", "tasks", "pending_withdrawals", "approved_withdrawals"])
                        labels = [("users", "Registered Users"), ("tasks", "Active Tasks"), ("pending_withdrawals", "Pending Withdrawals"), ("approved_withdrawals", "Approved Withdrawals")]
                        rows = [[{"text": ("✅ " if key in metrics else "▫️ ") + label, "callback_data": "created_admin:stats_toggle_" + key}] for key, label in labels]
                        rows.append([{"text": "⬅️ Back", "callback_data": "created_admin:statistics"}])
                        created_bot_send(bot, chat_id, "Choose which statistics users can see:", {"inline_keyboard": rows})
                elif action.startswith("stats_toggle_"):
                    if not bot.owner or not bot.owner.is_premium:
                        created_bot_send(bot, chat_id, "Customizable statistics is a Premium feature.")
                    else:
                        key = action.replace("stats_toggle_", "", 1)
                        allowed = {"users", "tasks", "pending_withdrawals", "approved_withdrawals"}
                        if key in allowed:
                            metrics = list(settings.get("statistics_metrics", ["users", "tasks", "pending_withdrawals", "approved_withdrawals"]))
                            if key in metrics:
                                metrics.remove(key)
                            else:
                                metrics.append(key)
                            settings["statistics_metrics"] = metrics
                            config.settings = settings
                            db.session.commit()
                        metrics = settings.get("statistics_metrics", [])
                        labels = [("users", "Registered Users"), ("tasks", "Active Tasks"), ("pending_withdrawals", "Pending Withdrawals"), ("approved_withdrawals", "Approved Withdrawals")]
                        rows = [[{"text": ("✅ " if metric in metrics else "▫️ ") + label, "callback_data": "created_admin:stats_toggle_" + metric}] for metric, label in labels]
                        rows.append([{"text": "⬅️ Back", "callback_data": "created_admin:statistics"}])
                        created_bot_send(bot, chat_id, "Choose which statistics users can see:", {"inline_keyboard": rows})
                elif action == "broadcast":
                    settings["admin_state"] = {"type": "broadcast_text"}
                    config.settings = settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send the text broadcast. It will be delivered to verified users of this bot.")
                elif action in ("earning", "withdrawal", "channels", "admins", "configuration", "statistics", "broadcast"):
                    labels = {
                        "earning": "EARNING SETTINGS",
                        "withdrawal": "WITHDRAWAL SETTINGS",
                        "channels": "CHANNEL SETTINGS",
                        "admins": "ADMIN MANAGEMENT",
                        "configuration": "CONFIGURATION",
                        "tasks": "TASKS SETTINGS",
                        "statistics": "STATISTICS",
                        "broadcast": "BROADCAST",
                    }
                    created_bot_send(bot, chat_id, f"⚙️ {labels[action]}\n\nThis section is being connected to its saved settings workflow.")
                telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id})
                return jsonify({"ok": True})
            if data == "created_verify" and chat_id:
                current_settings = config.settings if config and isinstance(config.settings, dict) else {}
                missing_channels = created_bot_missing_channels(bot, actor["id"], current_settings)
                if not missing_channels:
                    person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"])).first()
                    if not person:
                        person = BotMember(bot_id=bot.id, telegram_id=int(actor["id"]))
                        db.session.add(person)
                    person.username = actor.get("username")
                    person.first_name = actor.get("first_name")
                    person.verified = True
                    attach_pending_referral(bot, person)
                    db.session.commit()
                    if (current_settings.get("device_verification") or person.referred_by) and not person.device_verified:
                        device_url = f"{MINI_APP_URL.rstrip('/')}/device/{bot.id}" if MINI_APP_URL else ""
                        if device_url:
                            created_bot_send(bot, chat_id, "Membership verified. Complete device verification to continue.", {"inline_keyboard": [[{"text": "🔐 Verify This Device", "web_app": {"url": device_url}}]]})
                        else:
                            created_bot_send(bot, chat_id, "Device verification is enabled, but the Mini App URL is not configured. Contact the bot owner.")
                    else:
                        created_bot_send(bot, chat_id, "Welcome! Your membership is verified. Choose an option:", created_bot_menu(bot))
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Membership verified."})
                else:
                    created_bot_send(bot, chat_id, "Kindly join all required channels first.", created_bot_join_keyboard(missing_channels))
                    telegram_request("answerCallbackQuery", token=decrypt_token(bot.encrypted_token), payload={"callback_query_id": callback_id, "text": "Some channel memberships are still missing.", "show_alert": True})
            return jsonify({"ok": True})

        if message:
            chat = message.get("chat", {})
            actor = message.get("from", {})
            chat_id = chat.get("id")
            text_value = (message.get("text") or "").strip()
            if is_owner and current_settings.get("admin_state", {}).get("type") == "photo_welcome" and message.get("photo"):
                current_settings["welcome_photo_file_id"] = message["photo"][-1]["file_id"]
                current_settings.pop("admin_state", None)
                config.settings = current_settings
                db.session.commit()
                created_bot_send(bot, chat_id, "Welcome photo saved.")
                return jsonify({"ok": True})
            if chat.get("type") != "private" or not actor.get("id"):
                return jsonify({"ok": True})
            config = BotConfiguration.query.filter_by(bot_id=bot.id).first()
            current_settings = config.settings if config and isinstance(config.settings, dict) else {}
            is_owner = is_created_bot_admin(bot, actor["id"])
            if current_settings.get("paused") and not is_owner:
                created_bot_send(bot, chat_id, "This bot is currently stopped by its owner.")
                return jsonify({"ok": True})
            admin_state = current_settings.get("admin_state") if is_owner else None
            if admin_state:
                step = admin_state.get("step")
                state_data = admin_state.setdefault("data", {})
                if admin_state.get("type") == "gift_create":
                    gift_data = admin_state.setdefault("data", {})
                    step = admin_state.get("step")
                    if step == "code":
                        code = text_value.upper()
                        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", code):
                            created_bot_send(bot, chat_id, "Use 3–40 letters, numbers, _ or -.")
                            return jsonify({"ok": True})
                        if BotGiftCode.query.filter_by(bot_id=bot.id, code=code).first():
                            created_bot_send(bot, chat_id, "That gift code already exists. Send a different code.")
                            return jsonify({"ok": True})
                        gift_data["code"] = code
                        admin_state["step"] = "amount"
                        created_bot_send(bot, chat_id, "Send the gift code value (0 or more).")
                    elif step == "amount":
                        try:
                            amount = Decimal(text_value)
                            if not amount.is_finite() or amount < 0:
                                raise InvalidOperation()
                        except (InvalidOperation, ValueError):
                            created_bot_send(bot, chat_id, "Send a valid value of 0 or more.")
                            return jsonify({"ok": True})
                        gift_data["amount"] = str(amount)
                        admin_state["step"] = "uses"
                        created_bot_send(bot, chat_id, "Send the maximum number of times this code can be redeemed.")
                    elif step == "uses":
                        try:
                            max_uses = int(text_value)
                            if max_uses < 1:
                                raise ValueError()
                        except ValueError:
                            created_bot_send(bot, chat_id, "Send a whole number greater than zero.")
                            return jsonify({"ok": True})
                        gift = BotGiftCode(bot_id=bot.id, code=gift_data["code"], amount=Decimal(gift_data["amount"]), max_uses=max_uses)
                        db.session.add(gift)
                        current_settings.pop("admin_state", None)
                        config.settings = current_settings
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Gift code created: {gift.code}\nValue: {gift.amount}\nMaximum uses: {gift.max_uses}")
                        return jsonify({"ok": True})
                    config.settings = current_settings
                    db.session.commit()
                    return jsonify({"ok": True})
                if admin_state.get("type") == "whatsapp_channel_add":
                    link = text_value.strip()
                    if ai_request_is_restricted(link):
                        created_bot_send(bot, chat_id, "That channel link cannot be added.")
                        return jsonify({"ok": True})
                    if not (link.startswith("https://whatsapp.com/channel/") or link.startswith("https://chat.whatsapp.com/")):
                        created_bot_send(bot, chat_id, "Send a valid WhatsApp channel or invite link.")
                        return jsonify({"ok": True})
                    channels = current_settings.get("whatsapp_channels", [])
                    if link not in channels:
                        channels.append(link)
                    current_settings["whatsapp_channels"] = channels[:20]
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "WhatsApp channel link saved.")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "channel_add":
                    channel_value = text_value.strip()
                    if channel_value.startswith("https://t.me/"):
                        channel_value = "@" + channel_value.rsplit("/", 1)[-1].split("?", 1)[0]
                    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", channel_value):
                        created_bot_send(bot, chat_id, "Send a public channel username such as @channelname or a valid t.me link.")
                        return jsonify({"ok": True})
                    try:
                        bot_status = created_bot_api(bot, "getChatMember", {"chat_id": channel_value, "user_id": bot.bot_id})
                    except Exception:
                        bot_status = {}
                    if bot_status.get("status") not in ("administrator", "creator"):
                        created_bot_send(bot, chat_id, "The bot is not an administrator in that channel. Add it as an admin first.")
                        return jsonify({"ok": True})
                    key = "required_channels" if admin_state.get("kind") == "required" else "payment_channels"
                    channels = current_settings.get(key, [])
                    if channel_value not in channels:
                        channels.append(channel_value)
                    current_settings[key] = channels
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, f"Channel {channel_value} added successfully.")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "config_welcome":
                    current_settings["welcome_message"] = text_value[:3000]
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Welcome message saved.")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "broadcast_text":
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    members = BotMember.query.filter_by(bot_id=bot.id, verified=True).all()
                    sent = 0
                    failed = 0
                    for recipient in members:
                        try:
                            created_bot_send(bot, recipient.telegram_id, text_value[:3500])
                            sent += 1
                        except Exception:
                            failed += 1
                    created_bot_send(bot, chat_id, f"Broadcast complete. Sent: {sent}. Failed: {failed}.")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "support_reply":
                    target_id = int(admin_state.get("target_id", 0))
                    try:
                        created_bot_send(bot, target_id, "💬 MESSAGE FROM BOT OWNER\n\n" + text_value[:3500])
                        created_bot_send(bot, chat_id, "Reply sent.")
                    except Exception:
                        created_bot_send(bot, chat_id, "The reply could not be delivered. The user may have blocked the bot.")
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    return jsonify({"ok": True})
                if admin_state.get("type") == "admin_add":
                    try:
                        target_id = int(text_value)
                    except ValueError:
                        created_bot_send(bot, chat_id, "Send a valid Telegram ID.")
                        return jsonify({"ok": True})
                    if target_id == int(bot.owner.telegram_id):
                        created_bot_send(bot, chat_id, "The bot owner already has full admin access.")
                    elif BotAdmin.query.filter_by(bot_id=bot.id, telegram_id=target_id).first():
                        created_bot_send(bot, chat_id, "That user is already an admin.")
                    else:
                        db.session.add(BotAdmin(bot_id=bot.id, telegram_id=target_id, permissions={"all": True}))
                        db.session.commit()
                        created_bot_send(bot, chat_id, "Admin added successfully.")
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    return jsonify({"ok": True})
                if admin_state.get("type") == "set_number":
                    try:
                        number = Decimal(text_value)
                        if not number.is_finite() or number < 0:
                            raise InvalidOperation()
                    except (InvalidOperation, ValueError):
                        created_bot_send(bot, chat_id, "Send a valid number of 0 or more.")
                        return jsonify({"ok": True})
                    key = admin_state["key"]
                    configured_maximum = Decimal(str(current_settings.get("maximum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MAXIMUM", "0")))
                    if key == "minimum_withdrawal" and configured_maximum > 0 and number > configured_maximum:
                        created_bot_send(bot, chat_id, "The minimum cannot be greater than the current maximum.")
                        return jsonify({"ok": True})
                    configured_minimum = Decimal(str(current_settings.get("minimum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MINIMUM", "0")))
                    if key == "maximum_withdrawal" and number > 0 and number < configured_minimum:
                        created_bot_send(bot, chat_id, "The maximum cannot be lower than the current minimum.")
                        return jsonify({"ok": True})
                    current_settings[key] = str(number)
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, f"{key.replace('_', ' ').title()} saved: {number}")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "balance_adjust":
                    if admin_state.get("step") == "telegram_id":
                        try:
                            target_id = int(text_value)
                        except ValueError:
                            created_bot_send(bot, chat_id, "Send a valid Telegram ID.")
                            return jsonify({"ok": True})
                        target = BotMember.query.filter_by(bot_id=bot.id, telegram_id=target_id).first()
                        if not target:
                            current_settings.pop("admin_state", None)
                            config.settings = current_settings
                            db.session.commit()
                            created_bot_send(bot, chat_id, "User cannot be found.")
                            return jsonify({"ok": True})
                        admin_state["target_id"] = target_id
                        admin_state["step"] = "amount"
                        config.settings = current_settings
                        db.session.commit()
                        created_bot_send(bot, chat_id, "Send the amount to " + admin_state["operation"] + ".")
                        return jsonify({"ok": True})
                    try:
                        amount = Decimal(text_value)
                        if not amount.is_finite() or amount <= 0:
                            raise InvalidOperation()
                    except (InvalidOperation, ValueError):
                        created_bot_send(bot, chat_id, "Send a valid amount greater than zero.")
                        return jsonify({"ok": True})
                    target = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(admin_state["target_id"])).first()
                    if not target:
                        created_bot_send(bot, chat_id, "User cannot be found.")
                    else:
                        balance = Decimal(str(target.balance or "0"))
                        if admin_state["operation"] == "add":
                            target.balance = balance + amount
                        elif balance < amount:
                            created_bot_send(bot, chat_id, "The user's balance is too low to deduct that amount.")
                            return jsonify({"ok": True})
                        else:
                            target.balance = balance - amount
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Balance updated. New balance: {target.balance} {current_settings.get('currency') or os.getenv('DEFAULT_CURRENCY', 'NGN')}.")
                        try:
                            created_bot_send(bot, target.telegram_id, f"Your balance was updated by the bot owner. New balance: {target.balance} {current_settings.get('currency') or os.getenv('DEFAULT_CURRENCY', 'NGN')}.")
                        except Exception:
                            pass
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    return jsonify({"ok": True})
                if admin_state.get("type") == "task_required":
                    try:
                        required = int(text_value)
                        if required < 0:
                            raise ValueError()
                    except ValueError:
                        created_bot_send(bot, chat_id, "Send a whole number of 0 or more.")
                        return jsonify({"ok": True})
                    current_settings["required_tasks_before_withdrawal"] = required
                    current_settings.pop("admin_state", None)
                    config.settings = current_settings
                    db.session.commit()
                    created_bot_send(bot, chat_id, f"Required completed tasks before withdrawal set to {required}.")
                    return jsonify({"ok": True})
                if admin_state.get("type") == "task_add":
                    if step == "title":
                        if ai_request_is_restricted(text_value):
                            created_bot_send(bot, chat_id, "That task cannot be added.")
                            return jsonify({"ok": True})
                        state_data["title"] = text_value[:150]
                        admin_state["step"] = "description"
                        created_bot_send(bot, chat_id, "Send the task description.")
                    elif step == "description":
                        if ai_request_is_restricted(text_value):
                            created_bot_send(bot, chat_id, "That task cannot be added.")
                            return jsonify({"ok": True})
                        state_data["description"] = text_value[:2000]
                        admin_state["step"] = "link"
                        created_bot_send(bot, chat_id, "Send the task link (Telegram channel links are supported).")
                    elif step == "link":
                        if (ai_request_is_restricted(text_value) or "+" in text_value or "joinchat/" in text_value
                                or not (text_value.startswith("https://") or text_value.startswith("@"))):
                            created_bot_send(bot, chat_id, "That task link cannot be added. Use a public channel or secure website link.")
                            return jsonify({"ok": True})
                        state_data["link"] = text_value[:1000]
                        admin_state["step"] = "reward"
                        created_bot_send(bot, chat_id, "Send the reward amount. Use 0 for a non-reward task.")
                    elif step == "reward":
                        try:
                            reward = Decimal(text_value)
                            if reward < 0 or not reward.is_finite():
                                raise InvalidOperation()
                        except (InvalidOperation, ValueError):
                            created_bot_send(bot, chat_id, "Send a valid reward amount of 0 or more.")
                            return jsonify({"ok": True})
                        state_data["reward"] = str(reward)
                        admin_state["step"] = "success"
                        created_bot_send(bot, chat_id, "Send the success message users see after completion.")
                    elif step == "success":
                        task_link = state_data.get("link", "")
                        task_type = "channel" if "t.me/" in task_link or task_link.startswith("@") else "link"
                        task = BotTask(
                            bot_id=bot.id,
                            title=state_data["title"],
                            description=state_data.get("description", ""),
                            link=task_link,
                            reward=Decimal(state_data["reward"]),
                            success_message=text_value[:500],
                            task_type=task_type,
                        )
                        db.session.add(task)
                        current_settings.pop("admin_state", None)
                        config.settings = current_settings
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Task added: {task.title}\nReward: {task.reward}", {"inline_keyboard": [[{"text": "Back to Tasks Settings", "callback_data": "created_admin:tasks"}]]})
                        return jsonify({"ok": True})
                    config.settings = current_settings
                    db.session.commit()
                    return jsonify({"ok": True})
            user_state_key = f"bot_user_state:{bot.id}:{actor['id']}"
            user_state_row = AppSetting.query.filter_by(key=user_state_key).first()
            user_state = user_state_row.value if user_state_row and isinstance(user_state_row.value, dict) else None
            if text_value.startswith("/start"):
                start_parts = text_value.split(maxsplit=1)
                if len(start_parts) == 2:
                    try:
                        referrer_id = int(start_parts[1])
                        existing_member = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"])).first()
                        if referrer_id != int(actor["id"]) and not existing_member:
                            referral_key = f"bot_referral_pending:{bot.id}:{actor['id']}"
                            referral_row = AppSetting.query.filter_by(key=referral_key).first()
                            if not referral_row:
                                db.session.add(AppSetting(key=referral_key, value=referrer_id))
                                db.session.commit()
                    except ValueError:
                        pass
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"])).first()
                if not person:
                    person = BotMember(bot_id=bot.id, telegram_id=int(actor["id"]))
                    db.session.add(person)
                person.username = actor.get("username")
                person.first_name = actor.get("first_name")
                if bot.owner and int(bot.owner.telegram_id) == int(actor["id"]):
                    person.start_count = int(person.start_count or 0) + 1
                    db.session.commit()
                    if person.start_count == 1:
                        created_bot_send(bot, chat_id, "👑 Bot owner recognized. Send /start again to continue to the channel verification.")
                        return jsonify({"ok": True})
                missing_channels = created_bot_missing_channels(bot, actor["id"], current_settings)
                if missing_channels:
                    created_bot_send(
                        bot, chat_id,
                        "📢 Kindly join all compulsory channels, then tap I've Joined.",
                        created_bot_join_keyboard(missing_channels, current_settings),
                    )
                    return jsonify({"ok": True})
                person.first_name = actor.get("first_name")
                person.verified = True
                attach_pending_referral(bot, person)
                db.session.commit()
                if (current_settings.get("device_verification") or person.referred_by) and not person.device_verified:
                    device_url = f"{MINI_APP_URL.rstrip('/')}/device/{bot.id}" if MINI_APP_URL else ""
                    if device_url:
                        created_bot_send(bot, chat_id, "Channel membership verified. Complete device verification to continue.", {"inline_keyboard": [[{"text": "🔐 Verify This Device", "web_app": {"url": device_url}}]]})
                    else:
                        created_bot_send(bot, chat_id, "Device verification is enabled, but the Mini App URL is not configured. Contact the bot owner.")
                else:
                    welcome_text = current_settings.get("welcome_message") or f"Welcome to {bot.name}! Choose an option:"
                    if current_settings.get("welcome_photo_file_id"):
                        created_bot_send_photo(bot, chat_id, current_settings["welcome_photo_file_id"], welcome_text, created_bot_menu(bot))
                    else:
                        if current_settings.get("whatsapp_channels"):
                            created_bot_send(bot, chat_id, "📲 Optional WhatsApp channels:", created_bot_join_keyboard([], current_settings))
                        created_bot_send(bot, chat_id, welcome_text, created_bot_menu(bot))
            elif text_value == "/admin":
                if not is_created_bot_admin(bot, actor["id"]):
                    created_bot_send(bot, chat_id, "This admin panel is only available to the bot owner and approved admins.")
                else:
                    created_bot_send(bot, chat_id, "👑 BOT OWNER PANEL", created_bot_owner_panel())
            elif user_state:
                mode = user_state.get("mode")
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"]), verified=True).first()
                currency = current_settings.get("currency") or os.getenv("DEFAULT_CURRENCY", "NGN")
                if not person:
                    db.session.delete(user_state_row)
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Send /start to complete registration.")
                elif mode == "gift":
                    gift = BotGiftCode.query.filter_by(bot_id=bot.id, code=text_value.upper(), active=True).first()
                    if not gift or gift.uses >= gift.max_uses:
                        created_bot_send(bot, chat_id, "That gift code is invalid or has reached its use limit.")
                    else:
                        gift.uses += 1
                        person.balance = (person.balance or Decimal("0")) + gift.amount
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Gift code redeemed. Added {gift.amount} {currency} to your balance.")
                    db.session.delete(user_state_row)
                    db.session.commit()
                elif mode == "support":
                    db.session.delete(user_state_row)
                    db.session.commit()
                    created_bot_send(bot, chat_id, "Your support message has been sent to the bot owner.")
                    try:
                        created_bot_send(bot, bot.owner.telegram_id, f"💬 Support from @{actor.get('username') or actor['id']}\n\n{text_value[:3500]}", {"inline_keyboard": [[{"text": "Reply", "callback_data": f"created_support_reply:{actor['id']}"}]]})
                    except Exception:
                        pass
                elif mode == "withdraw_amount":
                    try:
                        amount = Decimal(text_value)
                        minimum = Decimal(str(current_settings.get("minimum_withdrawal", "0")))
                        maximum = Decimal(str(current_settings.get("maximum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MAXIMUM", "0")))
                        balance = Decimal(str(person.balance or "0"))
                        if not amount.is_finite() or amount <= 0 or amount < minimum or amount > maximum or amount > balance:
                            raise InvalidOperation()
                    except (InvalidOperation, ValueError):
                        created_bot_send(bot, chat_id, f"Enter a valid amount between {current_settings.get('minimum_withdrawal', '0')} and {current_settings.get('maximum_withdrawal', 'not set')} {currency}, not exceeding your balance.")
                    else:
                        user_state["amount"] = str(amount)
                        user_state["mode"] = "withdraw_details"
                        user_state_row.value = user_state
                        db.session.commit()
                        created_bot_send(bot, chat_id, "Send your withdrawal destination details. Never send passwords or login codes.")
                elif mode == "withdraw_details":
                    amount = Decimal(user_state["amount"])
                    minimum = Decimal(str(current_settings.get("minimum_withdrawal", "0")))
                    maximum = Decimal(str(current_settings.get("maximum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MAXIMUM", "0")))
                    if amount < minimum or amount > maximum or amount > Decimal(str(person.balance or "0")):
                        db.session.delete(user_state_row)
                        db.session.commit()
                        created_bot_send(bot, chat_id, "Your balance or withdrawal limits changed. Please start again.")
                    else:
                        withdrawal = BotWithdrawal(bot_id=bot.id, telegram_id=person.telegram_id, amount=amount, currency=currency, details=text_value[:1000])
                        person.balance = Decimal(str(person.balance or "0")) - amount
                        db.session.add(withdrawal)
                        db.session.delete(user_state_row)
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Withdrawal request submitted. Amount: {amount} {currency}. Status: Pending.")
                        try:
                            created_bot_send(bot, bot.owner.telegram_id, f"💸 New withdrawal request\nUser: {person.telegram_id}\nAmount: {amount} {currency}\nDetails: {text_value[:700]}")
                        except Exception:
                            pass
            elif text_value == "👥 Invite":
                created_bot_send(bot, chat_id, f"👥 YOUR INVITE LINK\n\nhttps://t.me/{bot.username}?start={actor['id']}\n\nShare this link with people you know.")
            elif text_value == "📋 Tasks":
                tasks = BotTask.query.filter_by(bot_id=bot.id, active=True).order_by(BotTask.id.asc()).all()
                if not tasks:
                    created_bot_send(bot, chat_id, "There are no active tasks right now.")
                else:
                    for task in tasks:
                        done = BotTaskCompletion.query.filter_by(bot_id=bot.id, task_id=task.id, telegram_id=int(actor["id"])).first()
                        if done:
                            created_bot_send(bot, chat_id, f"✅ {task.title}\nAlready completed.")
                            continue
                        buttons = []
                        if task.link:
                            buttons.append({"text": "Open Task", "url": task.link})
                        buttons.append({"text": "Verify / Complete", "callback_data": f"task_done:{task.id}"})
                        created_bot_send(bot, chat_id, f"📋 {task.title}\n\n{task.description}\n\nReward: {task.reward}", {"inline_keyboard": [buttons]})
            elif text_value == "🎁 Bonus":
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"]), verified=True).first()
                bonus = Decimal(str(current_settings.get("daily_bonus", "0")))
                if not person or bonus <= 0:
                    created_bot_send(bot, chat_id, "Daily bonus is not currently enabled.")
                else:
                    now = datetime.now(timezone.utc)
                    last = person.last_bonus_at
                    if last and last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    if last and last.date() == now.date():
                        created_bot_send(bot, chat_id, "You have already claimed today's bonus.")
                    else:
                        person.balance = (person.balance or Decimal("0")) + bonus
                        person.last_bonus_at = now
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"🎁 Daily bonus claimed: {bonus} {current_settings.get('currency', 'NGN')}")
            elif text_value == "🎟 Gift Code":
                user_state_row = AppSetting.query.filter_by(key=user_state_key).first()
                if user_state_row:
                    user_state_row.value = {"mode": "gift"}
                else:
                    db.session.add(AppSetting(key=user_state_key, value={"mode": "gift"}))
                db.session.commit()
                created_bot_send(bot, chat_id, "Send your gift code.")
            elif text_value == "💬 Support":
                user_state_row = AppSetting.query.filter_by(key=user_state_key).first()
                if user_state_row:
                    user_state_row.value = {"mode": "support"}
                else:
                    db.session.add(AppSetting(key=user_state_key, value={"mode": "support"}))
                db.session.commit()
                created_bot_send(bot, chat_id, "Send your support message.")
            elif text_value == "✉️ Owner's Chat":
                if bot.owner.username:
                    created_bot_send(bot, chat_id, f"Contact the bot owner: https://t.me/{bot.owner.username}")
                else:
                    created_bot_send(bot, chat_id, "The owner has not set a Telegram username.")
            elif text_value == "💸 Withdraw":
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"]), verified=True).first()
                if not person:
                    created_bot_send(bot, chat_id, "Send /start to complete registration first.")
                else:
                    minimum_limit = Decimal(str(current_settings.get("minimum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MINIMUM", "0")))
                    maximum_limit = Decimal(str(current_settings.get("maximum_withdrawal") or os.getenv("DEFAULT_WITHDRAWAL_MAXIMUM", "0")))
                    if maximum_limit <= 0:
                        created_bot_send(bot, chat_id, "Withdrawals are not configured yet. Please contact the bot owner.")
                        return jsonify({"ok": True})
                    required = int(current_settings.get("required_tasks_before_withdrawal", 0))
                    completed_count = BotTaskCompletion.query.filter_by(bot_id=bot.id, telegram_id=person.telegram_id).count()
                    if completed_count < required:
                        created_bot_send(bot, chat_id, f"Complete at least {required} tasks before requesting a withdrawal. You have completed {completed_count}.")
                    else:
                        user_state_row = AppSetting.query.filter_by(key=user_state_key).first()
                        if user_state_row:
                            user_state_row.value = {"mode": "withdraw_amount"}
                        else:
                            db.session.add(AppSetting(key=user_state_key, value={"mode": "withdraw_amount"}))
                        db.session.commit()
                        created_bot_send(bot, chat_id, f"Your balance is {person.balance} {current_settings.get('currency') or os.getenv('DEFAULT_CURRENCY', 'NGN')}. Withdrawal limits: {minimum_limit}–{maximum_limit}. Send the amount you want to withdraw.")
            elif text_value == "👤 Account":
                person = BotMember.query.filter_by(bot_id=bot.id, telegram_id=int(actor["id"]), verified=True).first()
                if not person:
                    created_bot_send(bot, chat_id, "Send /start to complete verification.")
                else:
                    currency = current_settings.get("currency") or os.getenv("DEFAULT_CURRENCY", "NGN")
                    created_bot_send(bot, chat_id, f"👤 ACCOUNT\n\nName: {person.first_name or 'User'}\nUsername: @{person.username or 'Not set'}\nBalance: {person.balance} {currency}")
            elif text_value == "📊 Statistics":
                metrics = current_settings.get("statistics_metrics", ["users"])
                lines = ["📊 BOT STATISTICS"]
                if "users" in metrics:
                    lines.append(f"Registered users: {BotMember.query.filter_by(bot_id=bot.id, verified=True).count()}")
                if "tasks" in metrics:
                    lines.append(f"Active tasks: {BotTask.query.filter_by(bot_id=bot.id, active=True).count()}")
                if "pending_withdrawals" in metrics:
                    lines.append(f"Pending withdrawals: {BotWithdrawal.query.filter_by(bot_id=bot.id, status='pending').count()}")
                if "approved_withdrawals" in metrics:
                    lines.append(f"Approved withdrawals: {BotWithdrawal.query.filter_by(bot_id=bot.id, status='approved').count()}")
                created_bot_send(bot, chat_id, "\n".join(lines) if len(lines) > 1 else "Statistics are currently hidden by the bot owner.")
            elif text_value == "🔄 Refresh":
                created_bot_send(bot, chat_id, "Your menu is refreshed.", created_bot_menu(bot))
            elif any(item.get("label") == text_value for item in current_settings.get("custom_menu", [])):
                selected = next(item for item in current_settings.get("custom_menu", []) if item.get("label") == text_value)
                created_bot_send(bot, chat_id, selected.get("reply", ""))
            else:
                created_bot_send(bot, chat_id, "Send /start to open the bot menu.")
        return jsonify({"ok": True})
    except Exception:
        app.logger.warning("Created bot update processing failed for bot id %s", bot.id)
        return jsonify({"ok": True})


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

if os.getenv("BOTWORLD_SKIP_SCHEMA_INIT") != "1":
    with app.app_context():
        db.create_all()
        user_columns = {column["name"] for column in inspect(db.engine).get_columns("user")}
        if "premium_activated_at" not in user_columns:
            try:
                db.session.execute(text('ALTER TABLE "user" ADD COLUMN premium_activated_at TIMESTAMP'))
                db.session.commit()
            except Exception:
                db.session.rollback()
                refreshed_columns = {column["name"] for column in inspect(db.engine).get_columns("user")}
                if "premium_activated_at" not in refreshed_columns:
                    raise


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
