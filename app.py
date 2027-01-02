import os
import re
import json
import hmac
import hashlib
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone
from functools import wraps

import requests
from flask import Flask, jsonify, request, send_from_directory
from flask_sqlalchemy import SQLAlchemy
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
    raise RuntimeError("SECRET_KEY must be configured in the hosting environment.")

db = SQLAlchemy(app)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "Elior_plus").strip()

FERNET_KEY = os.getenv("FERNET_KEY", "").strip()

# Keep the web app and creator bot able to start when the encryption key
# has not yet been added to the hosting environment. Existing encrypted
# tokens still require the original FERNET_KEY to be decrypted.
cipher = Fernet(FERNET_KEY.encode()) if FERNET_KEY else None


# --------------------------------------------------
# DATABASE MODELS
# --------------------------------------------------

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(db.BigInteger, unique=True, nullable=False)
    special_id = db.Column(db.String(8), unique=True, nullable=False)
    username = db.Column(db.String(100))
    first_name = db.Column(db.String(150))
    banned = db.Column(db.Boolean, default=False, nullable=False)
    ban_reason = db.Column(db.Text)
    premium_until = db.Column(db.DateTime(timezone=True))
    premium_activated_by = db.Column(db.BigInteger)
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
    was_active_before_ban = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )

    owner = db.relationship("User", backref="created_bots")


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


class MiniAppVerificationSession(db.Model):
    """Short-lived, single-use Telegram Mini App verification ticket."""
    id = db.Column(db.Integer, primary_key=True)
    ticket_hash = db.Column(db.String(64), unique=True, nullable=False, index=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    referrer_id = db.Column(db.BigInteger)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    verified_at = db.Column(db.DateTime(timezone=True))
    completed_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class BotAdmin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"))
    telegram_id = db.Column(db.BigInteger, nullable=False)
    permissions = db.Column(db.JSON, default=dict)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc)
    )


class AdminActionLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    admin_telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    action = db.Column(db.String(300), nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        index=True
    )


class BotUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    username = db.Column(db.String(100))
    first_name = db.Column(db.String(150))
    balance = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    referred_by = db.Column(db.Integer, db.ForeignKey("bot_user.id"))
    channel_verified = db.Column(db.Boolean, nullable=False, default=False)
    identity_verified = db.Column(db.Boolean, nullable=False, default=False)
    admin_notice_sent = db.Column(db.Boolean, nullable=False, default=False)
    bonus_next_at = db.Column(db.DateTime(timezone=True))
    saved_withdrawal_account = db.Column(db.String(300))
    menu_message_id = db.Column(db.BigInteger)
    menu_chat_id = db.Column(db.BigInteger)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class ReferralSecurityRecord(db.Model):
    """Persistent one-time referral reward reversal state for Channel Security."""
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    invitee_id = db.Column(db.Integer, db.ForeignKey("bot_user.id"), nullable=False, unique=True, index=True)
    inviter_id = db.Column(db.Integer, db.ForeignKey("bot_user.id"), nullable=False, index=True)
    reward_amount = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    deducted = db.Column(db.Boolean, nullable=False, default=False)
    restored = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    deducted_at = db.Column(db.DateTime(timezone=True))
    restored_at = db.Column(db.DateTime(timezone=True))


class BotWithdrawal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    bot_user_id = db.Column(db.Integer, db.ForeignKey("bot_user.id"), nullable=False, index=True)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    fee = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    net_amount = db.Column(db.Numeric(18, 2), nullable=False)
    account = db.Column(db.String(300), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    admin_message_id = db.Column(db.BigInteger)
    admin_chat_id = db.Column(db.BigInteger)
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


class Appeal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class InboxMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    category = db.Column(db.String(30), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), default="open", nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    handled_at = db.Column(db.DateTime(timezone=True))


class AppSetting(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.JSON)


class MiniAppChatMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    first_name = db.Column(db.String(150), nullable=False, default="BOT WORLD user")
    message = db.Column(db.String(1500), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class GiftCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=True, index=True)
    code = db.Column(db.String(32), unique=True, nullable=False, index=True)
    max_uses = db.Column(db.Integer, nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class GiftCodeRedemption(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    gift_code_id = db.Column(db.Integer, db.ForeignKey("gift_code.id"), nullable=False, index=True)
    bot_user_id = db.Column(db.Integer, db.ForeignKey("bot_user.id"), nullable=False, index=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    redeemed_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        db.UniqueConstraint("gift_code_id", "telegram_id", name="uq_gift_code_telegram_user"),
    )


class BotTaskCompletion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False, index=True)
    task_key = db.Column(db.String(40), nullable=False, index=True)
    bot_user_id = db.Column(db.Integer, db.ForeignKey("bot_user.id"), nullable=False, index=True)
    telegram_id = db.Column(db.BigInteger, nullable=False, index=True)
    status = db.Column(db.String(20), nullable=False, default="pending", index=True)
    reward = db.Column(db.Numeric(18, 2), nullable=False, default=0)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    approved_at = db.Column(db.DateTime(timezone=True))
    __table_args__ = (
        db.UniqueConstraint("bot_id", "task_key", "telegram_id", name="uq_bot_task_user"),
    )


# --------------------------------------------------
# GENERAL HELPERS
# --------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def generate_special_id():
    for _ in range(100):
        special_id = "BW" + str(secrets.randbelow(900000) + 100000)
        if not User.query.filter_by(special_id=special_id).first():
            return special_id

    raise RuntimeError("Could not generate a unique user ID.")


def encrypt_token(token):
    if cipher is None:
        raise RuntimeError(
            "Bot-token encryption is not configured. Add the original "
            "FERNET_KEY in the hosting environment before connecting bots."
        )
    return cipher.encrypt(token.encode()).decode()


def decrypt_token(token):
    if cipher is None:
        raise RuntimeError(
            "The original FERNET_KEY is required to read saved bot tokens."
        )
    try:
        return cipher.decrypt(token.encode()).decode()
    except InvalidToken:
        raise ValueError("Stored bot token cannot be decrypted with the configured FERNET_KEY.")


def telegram_request(method, token=None, payload=None):
    token = token or BOT_TOKEN

    if not token:
        raise RuntimeError("Telegram bot token is not configured.")

    response = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=payload or {},
        timeout=20
    )

    response.raise_for_status()
    data = response.json()

    if not data.get("ok"):
        raise ValueError(data.get("description", "Telegram request failed."))

    return data["result"]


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

        # All owner Mini App APIs are restricted server-side. The separate
        # verification endpoint above intentionally remains available to
        # ordinary users completing created-bot channel verification.
        if not OWNER_ID or str(user.telegram_id) != str(OWNER_ID):
            return jsonify({
                "ok": False,
                "error": "This section is under maintenance."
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
        "created_at": bot.created_at.isoformat(),
        "deleted": bot.deleted
    }


# --------------------------------------------------
# WEBSITE
# --------------------------------------------------

@app.get("/")
def home():
    return "BOT WORLD Creator Bot is running. Open the Telegram bot to continue.", 200


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "Botworld"})


@app.get("/miniapp")
def miniapp_home():
    return r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0a1019">
<title>BOT WORLD Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{color-scheme:dark;--bg:#0a1019;--panel:#111c29;--panel2:#172536;--line:#26384a;--text:#edf4f8;--muted:#8fa2b4;--accent:#70d6c3;--gold:#e7bd75;--danger:#f18c8c}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 80% -10%,#1c3a42 0,transparent 38%),var(--bg);color:var(--text);font-family:"DM Sans",sans-serif;min-height:100vh}button,input,textarea{font:inherit}button{cursor:pointer}.shell{max-width:1240px;margin:auto;padding:22px;display:grid;grid-template-columns:245px minmax(0,1fr);gap:22px;min-height:100vh}.side{background:rgba(17,28,41,.92);border:1px solid var(--line);border-radius:22px;padding:22px 14px;height:calc(100vh - 44px);position:sticky;top:22px;display:flex;flex-direction:column}.brand{display:flex;align-items:center;gap:11px;padding:3px 9px 25px}.brandmark{width:39px;height:39px;border-radius:13px;background:linear-gradient(145deg,#70d6c3,#b6e6cf);display:grid;place-items:center;color:#09211f;font:800 17px Manrope}.brand strong{font:800 15px Manrope;letter-spacing:.06em}.brand small{display:block;color:var(--muted);font-size:10px;letter-spacing:.15em;margin-top:3px}.navlabel{color:#63788b;font-size:10px;font-weight:700;letter-spacing:.16em;padding:12px 12px 8px}.nav{display:grid;gap:5px}.nav button{border:0;background:transparent;color:#9db0c1;text-align:left;padding:11px 12px;border-radius:12px;font-size:13px;display:flex;align-items:center;gap:11px}.nav button:hover,.nav button.active{background:#1d3440;color:#eafff8}.nav button.active{box-shadow:inset 3px 0 var(--accent)}.nav .ico{width:20px;text-align:center;font-size:16px}.sidefoot{margin-top:auto;border-top:1px solid var(--line);padding:16px 9px 0;color:var(--muted);font-size:11px;line-height:1.6}.main{min-width:0;padding:6px 0 30px}.top{display:flex;align-items:center;justify-content:space-between;margin:4px 0 25px}.eyebrow{color:var(--accent);font-size:10px;font-weight:700;letter-spacing:.18em;text-transform:uppercase}.top h1{font:800 clamp(24px,4vw,34px) Manrope;margin:6px 0 0;letter-spacing:-.04em}.ownerpill{border:1px solid #31564f;background:#122923;color:#b5f3df;padding:8px 12px;border-radius:30px;font-size:11px;font-weight:700}.mobilebar{display:none}.view{display:none;animation:enter .22s ease}.view.active{display:block}@keyframes enter{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}.hero{background:linear-gradient(115deg,#153b3b,#142b35 60%,#17283a);border:1px solid #31534f;border-radius:22px;padding:25px;position:relative;overflow:hidden}.hero:after{content:"";position:absolute;width:220px;height:220px;border:1px solid #a5e6d41c;border-radius:50%;right:-50px;top:-110px;box-shadow:0 0 0 24px #a5e6d408,0 0 0 48px #a5e6d406}.hero h2{font:800 23px Manrope;margin:8px 0}.hero p{color:#b5c9c7;max-width:520px;font-size:13px;line-height:1.65;margin:0}.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:13px;margin-top:15px}.stat,.panel,.botcard,.message{background:var(--panel);border:1px solid var(--line);border-radius:17px;padding:17px}.stat small,.muted{color:var(--muted);font-size:11px}.stat strong{display:block;font:800 25px Manrope;margin-top:8px}.sectionhead{display:flex;justify-content:space-between;align-items:center;margin:24px 0 12px}.sectionhead h2{font:700 16px Manrope;margin:0}.sectionhead p{color:var(--muted);font-size:11px;margin:5px 0 0}.panel{margin-top:13px}.row{display:flex;align-items:center;justify-content:space-between;gap:12px}.btn{border:1px solid #35594f;background:#173b37;color:#c9fff0;border-radius:11px;padding:10px 13px;font-size:12px;font-weight:700}.btn.secondary{background:#172536;border-color:var(--line);color:#d7e3ec}.btn.danger{background:#351f25;border-color:#633740;color:#ffb5b5}.btn:disabled{opacity:.45;cursor:not-allowed}.field{width:100%;background:#0c1621;border:1px solid #2a4051;border-radius:11px;color:var(--text);padding:12px 13px;outline:none;font-size:13px}.field:focus{border-color:var(--accent)}textarea.field{min-height:105px;resize:vertical}.formrow{display:flex;gap:9px;margin-top:12px}.formrow .field{flex:1;min-width:0}.botlist{display:grid;gap:10px}.botcard h3{font:700 14px Manrope;margin:0 0 4px}.tag{font-size:10px;border-radius:30px;padding:5px 8px;background:#183c34;color:#a8ead8}.tag.off{background:#352a25;color:#edc18b}.actions{display:flex;flex-wrap:wrap;gap:7px;margin-top:13px}.empty{padding:32px 18px;text-align:center;color:var(--muted);background:#101a26;border:1px dashed #304252;border-radius:16px;font-size:12px;line-height:1.7}.empty b{display:block;color:var(--text);font:700 14px Manrope;margin-bottom:5px}.list{display:grid;gap:9px}.item{padding:13px;background:#0e1925;border:1px solid var(--line);border-radius:12px}.item strong{font-size:12px}.item p{font-size:12px;line-height:1.55;color:#c1cfda;white-space:pre-wrap;overflow-wrap:anywhere}.chatlog{display:grid;gap:9px;max-height:52vh;overflow:auto}.bubble{max-width:88%;padding:11px 13px;border-radius:14px;background:#172a38;border:1px solid #2b4352;font-size:12px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere}.bubble.mine{margin-left:auto;background:#173a35;border-color:#2d6558}.bubble small{display:block;color:#8ea8b4;font-size:9px;margin-top:5px}.notice{padding:12px 14px;border-radius:12px;background:#162d2b;border:1px solid #2d534a;color:#bcebdc;font-size:12px;line-height:1.55}.notice.warn{background:#30271c;border-color:#59452b;color:#f1d3a0}.hidden{display:none!important}.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:#e4f7ef;color:#10251f;padding:11px 16px;border-radius:12px;font-size:12px;font-weight:700;box-shadow:0 8px 30px #0007;z-index:30}.maintenance{min-height:100vh;display:grid;place-items:center;padding:25px;text-align:center}.maintenance .card{max-width:390px;background:#111c29;border:1px solid #2b3d4e;border-radius:22px;padding:34px 25px}.maintenance h1{font:800 22px Manrope}.maintenance p{color:var(--muted);font-size:13px;line-height:1.65}.spinner{width:32px;height:32px;border:3px solid #304252;border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite;margin:0 auto 15px}@keyframes spin{to{transform:rotate(360deg)}}@media(max-width:760px){.shell{display:block;padding:14px}.side{display:none}.mobilebar{display:flex;align-items:center;justify-content:space-between;margin-bottom:22px}.mobilebar button{background:#152636;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:9px 12px}.mobilemenu{display:none;background:var(--panel);border:1px solid var(--line);border-radius:15px;padding:8px;margin-bottom:18px}.mobilemenu.open{display:grid;grid-template-columns:repeat(2,1fr);gap:4px}.mobilemenu button{border:0;background:transparent;color:#b8c7d2;text-align:left;padding:10px;border-radius:9px;font-size:12px}.mobilemenu button.active{background:#1d3440;color:#eafff8}.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.top{margin-bottom:18px}.hero{padding:20px}.hero h2{font-size:20px}}@media(max-width:390px){.grid{gap:8px}.stat{padding:13px}.stat strong{font-size:21px}.formrow{flex-direction:column}}
</style>
</head>
<body>
<div id="gate" class="maintenance"><div class="card"><div class="spinner"></div><h1 id="gateTitle">Checking owner access</h1><p id="gateText">BOT WORLD is verifying this Telegram session.</p></div></div>
<div id="app" class="shell hidden">
<aside class="side">
<div class="brand"><div class="brandmark">BW</div><div><strong>BOT WORLD</strong><small>OWNER MINI APP</small></div></div>
<div class="navlabel">WORKSPACE</div><nav class="nav" id="desktopNav"></nav>
<div class="sidefoot">Private owner workspace<br>Secure Telegram session</div>
</aside>
<main class="main">
<div class="mobilebar"><div class="brand" style="padding:0"><div class="brandmark">BW</div><div><strong>BOT WORLD</strong><small>OWNER MINI APP</small></div></div><button id="menuToggle">☰ Menu</button></div>
<nav class="mobilemenu" id="mobileNav"></nav>
<header class="top"><div><div class="eyebrow">OWNER WORKSPACE</div><h1 id="pageTitle">Dashboard</h1></div><div class="ownerpill">✦ OWNER ACCESS</div></header>
<section class="view active" id="view-dashboard">
<div class="hero"><div class="eyebrow">BOT WORLD CONTROL CENTER</div><h2 id="welcome">Welcome back.</h2><p>Your private workspace for managing BOT WORLD, reviewing activity and keeping your projects organised.</p></div>
<div class="grid" id="dashStats"></div>
<div class="sectionhead"><div><h2>Account overview</h2><p>Your BOT WORLD owner account</p></div></div>
<div class="panel" id="accountCard">Loading account…</div>
<div class="sectionhead"><div><h2>Quick access</h2><p>Jump into a workspace</p></div></div>
<div class="grid" id="quickAccess"></div>
</section>
<section class="view" id="view-bots"><div class="sectionhead"><div><h2>Your connected bots</h2><p>Manage the bots registered to your BOT WORLD account.</p></div><button class="btn" id="connectBotBtn">＋ Connect bot</button></div><div id="botsList" class="botlist"><div class="empty">Loading your bots…</div></div></section>
<section class="view" id="view-premium"><div class="hero"><div class="eyebrow">MEMBERSHIP</div><h2 id="premiumTitle">Checking Premium status</h2><p id="premiumDesc">Your membership information appears here.</p></div><div class="grid" id="premiumStats"></div><div class="panel"><div class="row"><div><b>Premium renewal</b><p class="muted">Contact the BOT WORLD team for renewal information.</p></div><a class="btn" href="https://t.me/Elior_plus" target="_blank" rel="noreferrer">Renew Premium</a></div></div></section>
<section class="view" id="view-statistics"><div class="sectionhead"><div><h2>Platform statistics</h2><p>Live counts from the BOT WORLD database.</p></div><button class="btn secondary" id="refreshStats">↻ Refresh</button></div><div class="grid" id="platformStats"></div><div class="panel" id="createdByCard"></div></section>
<section class="view" id="view-support"><div class="sectionhead"><div><h2>Support desk</h2><p>Send a message to BOT WORLD administration.</p></div></div><div class="panel"><textarea class="field" id="supportText" placeholder="Write your support message…"></textarea><div class="formrow"><button class="btn" id="sendSupport">Send message</button></div><p class="muted" id="supportStatus"></p></div><div class="sectionhead"><div><h2>Support history</h2><p>Messages submitted from this account.</p></div><button class="btn secondary" id="refreshSupport">↻ Refresh</button></div><div id="supportHistory" class="list"></div></section>
<section class="view" id="view-promotion"><div class="empty"><b>Coming Soon!</b>Promotion tools are not available yet.</div></section>
<section class="view" id="view-search"><div class="sectionhead"><div><h2>Find a BOT WORLD bot</h2><p>Search by Telegram bot username.</p></div></div><div class="panel"><div class="formrow"><input class="field" id="searchInput" placeholder="Enter bot username, e.g. @example_bot"><button class="btn" id="searchButton">Search</button></div><div id="searchResult" style="margin-top:14px"></div></div></section>
<section class="view" id="view-chats"><div class="sectionhead"><div><h2>Community chat</h2><p>Shared BOT WORLD chat space.</p></div><button class="btn secondary" id="refreshChat">↻ Refresh</button></div><div class="panel"><div class="chatlog" id="chatLog"><div class="empty">Loading community chat…</div></div><div class="formrow"><input class="field" id="chatInput" maxlength="1500" placeholder="Write a community message…"><button class="btn" id="sendChat">Send</button></div></div></section>
<section class="view" id="view-ai"><div class="hero"><div class="eyebrow">AI WORKSPACE</div><h2>AI Creation</h2><p>Give instructions to one of your connected Telegram bots. AI changes are saved only to the bot you select.</p></div><div class="panel"><label class="muted" for="aiBotSelect">Select your connected bot</label><select class="field" id="aiBotSelect" style="margin-top:7px"><option value="">Loading your bots…</option></select><textarea class="field" id="aiInstruction" style="margin-top:12px;min-height:135px" placeholder="Example: Make this bot an auto-verification bot. Ask users for a public channel link and check whether this bot has been added."></textarea><div class="actions"><button class="btn" id="applyAIInstruction">Apply instruction</button><button class="btn secondary" id="refreshAI">Refresh bots</button></div><p class="muted" id="aiStatus">Groq runs on the server. Your API key is never sent to the Mini App.</p><div id="aiResult"></div></div></section>
<section class="view" id="view-history"><div class="sectionhead"><div><h2>History</h2><p>Saved AI conversations and projects will appear here.</p></div><button class="btn secondary" id="refreshHistory">↻ Refresh</button></div><div id="historyList" class="list"><div class="empty"><b>No saved history yet</b>AI Creation is waiting for your API configuration. Previous projects will appear here when available.</div></div></section>
</main></div>
<div id="toast" class="toast hidden"></div>
<script>
(function(){
const webApp=window.Telegram&&window.Telegram.WebApp;
const initData=webApp&&webApp.initData?webApp.initData:"";
const gate=document.getElementById("gate"),app=document.getElementById("app");
const names=[["dashboard","⌂","Dashboard"],["bots","▣","My Bots"],["premium","✦","Premium"],["statistics","▤","Statistics"],["support","✉","Support"],["promotion","↗","Promotion"],["search","⌕","Search"],["chats","◉","Chats"],["ai","✧","AI Creation"],["history","◷","History"]];
let active="dashboard",toastTimer=null;
function escapeHtml(value){return String(value??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));}
function notify(message){const t=document.getElementById("toast");t.textContent=message;t.classList.remove("hidden");clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.classList.add("hidden"),2600);}
async function api(path,options){const response=await fetch(path,{...(options||{}),headers:{"Content-Type":"application/json","X-Telegram-Init-Data":initData,...((options&&options.headers)||{})}});const data=await response.json().catch(()=>({}));if(!response.ok||data.ok===false)throw new Error(data.error||"Request failed.");return data;}
function renderNav(){["desktopNav","mobileNav"].forEach(id=>{const nav=document.getElementById(id);nav.innerHTML=names.map(([key,ico,label])=>'<button data-view="'+key+'" class="'+(active===key?"active":"")+'"><span class="ico">'+ico+'</span>'+label+'</button>').join("");nav.querySelectorAll("button").forEach(btn=>btn.addEventListener("click",()=>openView(btn.dataset.view)));});}
function openView(key){active=key;document.querySelectorAll(".view").forEach(v=>v.classList.toggle("active",v.id==="view-"+key));document.getElementById("pageTitle").textContent=names.find(x=>x[0]===key)[2];renderNav();document.getElementById("mobileNav").classList.remove("open");if(key==="bots")loadBots();if(key==="premium")loadDashboard();if(key==="statistics")loadStats();if(key==="support")loadSupport();if(key==="chats")loadChats();if(key==="ai")loadAIBots();if(key==="history")loadHistory();}
function stat(label,value,sub){return '<div class="stat"><small>'+escapeHtml(label)+'</small><strong>'+escapeHtml(value)+'</strong><small>'+escapeHtml(sub||"")+'</small></div>';}
async function loadDashboard(){try{const [me,d]=await Promise.all([api("/api/me"),api("/api/dashboard")]);const user=me.user||{};document.getElementById("welcome").textContent="Welcome back, "+(user.first_name||"Owner") +".";document.getElementById("dashStats").innerHTML=stat("Connected bots",d.active_bots,"Currently active")+stat("Total bots",d.total_bots,"Registered to your account")+stat("Membership",user.premium?"Premium":"Free",user.premium_until?"Active membership":"Standard account");document.getElementById("accountCard").innerHTML='<div class="row"><div><b>'+escapeHtml(user.first_name||"BOT WORLD Owner")+'</b><p class="muted">@'+escapeHtml(user.username||"username not set")+'</p></div><span class="tag">OWNER</span></div><div class="grid">'+stat("Special User ID",d.special_id,"BOT WORLD account")+stat("Premium expiry",user.premium_until?new Date(user.premium_until).toLocaleDateString():"—","Membership date")+stat("Deleted bots",d.deleted_bots,"In your account history")+'</div>';document.getElementById("quickAccess").innerHTML=names.filter(x=>["bots","statistics","support","search","ai","history"].includes(x[0])).map(x=>'<button class="panel" data-quick="'+x[0]+'" style="text-align:left;color:var(--text);border:1px solid var(--line)"><b>'+x[1]+' '+x[2]+'</b><p class="muted">Open '+x[2]+'</p></button>').join("");document.querySelectorAll("[data-quick]").forEach(b=>b.addEventListener("click",()=>openView(b.dataset.quick)));document.getElementById("premiumTitle").textContent=user.premium?"Premium is active":"Free membership";document.getElementById("premiumDesc").textContent=user.premium?"Your Premium membership is currently active.":"Your account is currently on the Free plan.";document.getElementById("premiumStats").innerHTML=stat("Current plan",user.premium?"Premium":"Free","Account membership")+stat("Expiry",user.premium_until?new Date(user.premium_until).toLocaleDateString():"Not active","Local date");}catch(e){showFailure(e);}}
async function loadBots(){const box=document.getElementById("botsList");box.innerHTML='<div class="empty">Loading your bots…</div>';try{const d=await api("/api/bots");if(!d.bots.length){box.innerHTML='<div class="empty"><b>No connected bots yet</b>Connect a bot to see it here.</div>';return;}box.innerHTML=d.bots.map(b=>'<article class="botcard" data-bot="'+b.id+'"><div class="row"><div><h3>'+escapeHtml(b.name)+'</h3><span class="muted">@'+escapeHtml(b.username)+'</span></div><span class="tag '+(b.active?"":"off")+'">'+(b.active?"ACTIVE":"PAUSED")+'</span></div><p class="muted">Created '+new Date(b.created_at).toLocaleDateString()+'</p><div class="row"><span class="muted token" id="token-'+b.id+'">Token: ••••••••••••••••</span><button class="btn secondary" data-token="'+b.id+'">Reveal / Copy</button></div><div class="actions"><button class="btn secondary" data-toggle="'+b.id+'">'+(b.active?"Pause bot":"Resume bot")+'</button><button class="btn danger" data-delete="'+b.id+'">Disconnect</button></div></article>').join("");box.querySelectorAll("[data-token]").forEach(btn=>btn.addEventListener("click",()=>revealToken(btn.dataset.token)));box.querySelectorAll("[data-toggle]").forEach(btn=>btn.addEventListener("click",()=>toggleBot(btn.dataset.toggle)));box.querySelectorAll("[data-delete]").forEach(btn=>btn.addEventListener("click",()=>deleteBot(btn.dataset.delete)));}catch(e){box.innerHTML='<div class="empty">'+escapeHtml(e.message)+'</div>';}}
async function revealToken(id){try{const d=await api("/api/bots/"+id+"/token");const token=d.token;document.getElementById("token-"+id).textContent="Token: "+token;await navigator.clipboard.writeText(token).catch(()=>{});notify("Token revealed. Copy attempted.");}catch(e){notify(e.message);}}
async function toggleBot(id){try{await api("/api/bots/"+id+"/toggle",{method:"POST",body:"{}"});loadBots();notify("Bot status updated.");}catch(e){notify(e.message);}}
async function deleteBot(id){if(!confirm("Disconnect this bot from BOT WORLD? Its Telegram bot and existing user records will not be deleted."))return;try{await api("/api/bots/"+id+"/delete",{method:"POST",body:"{}"});loadBots();loadDashboard();notify("Bot disconnected.");}catch(e){notify(e.message);}}
async function connectBot(){const token=prompt("Enter the BotFather API token:");if(!token)return;try{await api("/api/bots/connect",{method:"POST",body:JSON.stringify({token})});loadBots();loadDashboard();notify("Bot connected successfully.");}catch(e){notify(e.message);}}
async function loadStats(){try{const d=await api("/api/miniapp/statistics");document.getElementById("platformStats").innerHTML=stat("Registered users",d.total_users,"All BOT WORLD accounts")+stat("Bots created",d.total_bots,"Including disconnected bots")+stat("Active bots",d.active_bots,"Currently running")+stat("Premium users",d.premium_users,"Active Premium memberships")+stat("Deleted bots",d.deleted_bots,"Soft-deleted bot records")+stat("Support messages",d.support_messages,"Platform support history");document.getElementById("createdByCard").innerHTML='<b>Created By</b><p class="muted">'+escapeHtml(d.created_by||"BOT WORLD")+'</p>';}catch(e){showFailure(e);}}
async function loadSupport(){try{const d=await api("/api/owner/messages");document.getElementById("supportHistory").innerHTML=d.messages.length?d.messages.map(m=>'<article class="item"><div class="row"><strong>Support message #'+m.id+'</strong><span class="muted">'+new Date(m.created_at).toLocaleString()+'</span></div><p>'+escapeHtml(m.message)+'</p>'+(m.reply?'<div class="notice">Admin reply: '+escapeHtml(m.reply)+'</div>':'<span class="muted">Awaiting reply</span>')+'</article>').join(""):'<div class="empty">No support messages yet.</div>';}catch(e){document.getElementById("supportHistory").innerHTML='<div class="empty">'+escapeHtml(e.message)+'</div>';}}
async function sendSupport(){const field=document.getElementById("supportText"),status=document.getElementById("supportStatus");const message=field.value.trim();if(!message){status.textContent="Enter a message first.";return;}try{const d=await api("/api/support",{method:"POST",body:JSON.stringify({message})});status.textContent=d.message||"Message saved.";field.value="";loadSupport();}catch(e){status.textContent=e.message;}}
async function searchBot(){const q=document.getElementById("searchInput").value.trim();const result=document.getElementById("searchResult");if(!q){result.innerHTML='<div class="empty">Enter a bot username to search.</div>';return;}result.innerHTML='<div class="muted">Searching…</div>';try{const d=await api("/api/bots/search?q="+encodeURIComponent(q));result.innerHTML=d.found?'<article class="botcard"><div class="row"><h3>'+escapeHtml(d.bot.name)+'</h3><span class="tag '+(d.bot.active?"":"off")+'">'+(d.bot.active?"ACTIVE":"INACTIVE")+'</span></div><p>@'+escapeHtml(d.bot.username)+'</p><p class="muted">Created by: '+escapeHtml(d.bot.created_by)+'<br>Created: '+new Date(d.bot.created_at).toLocaleDateString()+'</p></article>':'<div class="empty">'+escapeHtml(d.message)+'</div>';}catch(e){result.innerHTML='<div class="empty">'+escapeHtml(e.message)+'</div>';}}
async function loadChats(){const box=document.getElementById("chatLog");try{const d=await api("/api/miniapp/chats");box.innerHTML=d.messages.length?d.messages.map(m=>'<div class="bubble '+(String(m.telegram_id)===String(d.current_user_id)?"mine":"")+'">'+escapeHtml(m.first_name||"BOT WORLD user")+'<br>'+escapeHtml(m.message)+'<small>'+new Date(m.created_at).toLocaleString()+'</small></div>').join(""):'<div class="empty">No community messages yet. Start the conversation.</div>';box.scrollTop=box.scrollHeight;}catch(e){box.innerHTML='<div class="empty">'+escapeHtml(e.message)+'</div>';}}
async function sendChat(){const field=document.getElementById("chatInput"),message=field.value.trim();if(!message)return;try{await api("/api/miniapp/chats",{method:"POST",body:JSON.stringify({message})});field.value="";loadChats();}catch(e){notify(e.message);}}
async function loadAIBots(){const select=document.getElementById("aiBotSelect");try{const d=await api("/api/bots");select.innerHTML=d.bots.length?d.bots.map(b=>'<option value="'+b.id+'">'+escapeHtml(b.name)+' (@'+escapeHtml(b.username)+')'+(b.active?"":" — PAUSED")+'</option>').join(""):'<option value="">No connected bots</option>';}catch(e){select.innerHTML='<option value="">Could not load bots</option>';document.getElementById("aiStatus").textContent=e.message;}}
async function applyAIInstruction(){const botId=document.getElementById("aiBotSelect").value;const instruction=document.getElementById("aiInstruction").value.trim();const status=document.getElementById("aiStatus");const result=document.getElementById("aiResult");if(!botId){status.textContent="Connect a bot first, then select it.";return;}if(!instruction){status.textContent="Enter the instruction you want applied.";return;}status.textContent="AI is analysing your instruction…";result.innerHTML="";document.getElementById("applyAIInstruction").disabled=true;try{const d=await api("/api/miniapp/ai/create",{method:"POST",body:JSON.stringify({bot_id:Number(botId),instruction})});status.textContent=d.message;result.innerHTML='<div class="notice" style="margin-top:12px"><b>Applied to selected bot</b><p>'+escapeHtml(d.summary)+'</p></div>';document.getElementById("aiInstruction").value="";}catch(e){status.textContent=e.message;}finally{document.getElementById("applyAIInstruction").disabled=false;}}
async function loadHistory(){const box=document.getElementById("historyList");try{const d=await api("/api/miniapp/history");box.innerHTML=d.items.length?d.items.map(x=>'<article class="item"><strong>'+escapeHtml(x.title)+'</strong><p class="muted">'+escapeHtml(x.kind)+' · '+new Date(x.created_at).toLocaleString()+'</p></article>').join(""):'<div class="empty"><b>No saved history yet</b>AI Creation is waiting for your API configuration. Previous projects will appear here when available.</div>';}catch(e){box.innerHTML='<div class="empty">'+escapeHtml(e.message)+'</div>';}}
async function showFailure(e){document.getElementById("gate").classList.remove("hidden");app.classList.add("hidden");document.getElementById("gateTitle").textContent="Mini App unavailable";document.getElementById("gateText").textContent=e.message||"Could not load BOT WORLD."; }
document.getElementById("menuToggle").addEventListener("click",()=>document.getElementById("mobileNav").classList.toggle("open"));
document.getElementById("connectBotBtn").addEventListener("click",connectBot);
document.getElementById("refreshStats").addEventListener("click",loadStats);
document.getElementById("sendSupport").addEventListener("click",sendSupport);
document.getElementById("refreshSupport").addEventListener("click",loadSupport);
document.getElementById("searchButton").addEventListener("click",searchBot);
document.getElementById("searchInput").addEventListener("keydown",e=>{if(e.key==="Enter")searchBot();});
document.getElementById("refreshChat").addEventListener("click",loadChats);
document.getElementById("sendChat").addEventListener("click",sendChat);
document.getElementById("chatInput").addEventListener("keydown",e=>{if(e.key==="Enter")sendChat();});
document.getElementById("refreshHistory").addEventListener("click",loadHistory);
document.getElementById("applyAIInstruction").addEventListener("click",applyAIInstruction);
document.getElementById("refreshAI").addEventListener("click",loadAIBots);
if(!webApp||!initData){document.getElementById("gateTitle").textContent="This section is under maintenance";document.getElementById("gateText").textContent="Open BOT WORLD Mini App from its Telegram button using the owner account.";}
else{webApp.ready();webApp.expand();api("/api/me").then(()=>{gate.classList.add("hidden");app.classList.remove("hidden");renderNav();loadDashboard();}).catch(e=>{document.getElementById("gateTitle").textContent="This section is under maintenance";document.getElementById("gateText").textContent=e.message||"Only the BOT WORLD owner can open this section.";});}
})();
</script>
</body></html>"""


@app.get("/miniapp/verify/<ticket>")
def miniapp_verify_page(ticket):
    ticket_hash = hashlib.sha256(ticket.encode()).hexdigest()
    session = MiniAppVerificationSession.query.filter_by(ticket_hash=ticket_hash).first()
    now = datetime.now(timezone.utc)
    if not session or session.completed_at or session.expires_at <= now:
        return "This verification link has expired. Return to the Telegram bot and request a new one.", 410
    safe_ticket = json.dumps(ticket)
    page = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#101827"><title>Verify Your Account</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(circle at top,#263b62,#101827 65%);color:#fff;font-family:Arial,sans-serif;display:grid;place-items:center}
.card{width:min(90%,420px);padding:34px 26px;text-align:center;background:#18243a;border:1px solid #34445f;border-radius:22px;box-shadow:0 18px 55px #0006}
.spinner{width:66px;height:66px;border:5px solid #ffffff25;border-top-color:#69a7ff;border-radius:50%;margin:8px auto 24px;animation:spin .85s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}h2{margin:0 0 12px}p{color:#c8d4e8;line-height:1.55}.status{font-size:14px;color:#8fbaff;margin-top:18px}
.letters{display:flex;justify-content:center;gap:8px;margin:20px 0 8px}.letter{width:38px;height:42px;border:1px solid #405474;border-radius:10px;display:grid;place-items:center;font-size:20px;font-weight:700;color:#71829d;opacity:.35;transform:scale(.94);transition:all .25s}.letter.done{opacity:1;color:#fff;background:#25466e;border-color:#69a7ff;transform:scale(1)}.failed .spinner{animation:none;border-color:#ff7373}.success .spinner{animation:none;border-color:#62d99b}
</style></head><body><main class="card" id="card"><div class="spinner"></div><h2 id="heading">Verifying your account</h2>
<p id="message">BOT WORLD is checking the Telegram account connected to this bot. Please keep this page open.</p>
<div class="letters" id="letters"><span class="letter">V</span><span class="letter">E</span><span class="letter">R</span><span class="letter">I</span><span class="letter">F</span><span class="letter">Y</span></div>
<div class="status" id="status">Starting verification…</div></main>
<script>
(async function(){
 const ticket=__TICKET__;
 const card=document.getElementById("card"),heading=document.getElementById("heading"),message=document.getElementById("message"),status=document.getElementById("status");
 const letters=Array.from(document.querySelectorAll(".letter"));
 const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 function fail(text){card.classList.add("failed");heading.textContent="Unverified";message.textContent=text;status.textContent="Return to the Telegram bot. Your account has not been verified.";}
 const webApp=window.Telegram&&window.Telegram.WebApp;
 if(!webApp){fail("Open this page from the Verify Your Account button inside Telegram.");return;}
 webApp.ready();webApp.expand();
 if(!webApp.initData){fail("Telegram did not provide a signed account session. Reopen verification from the bot.");return;}
 let finished=false;
 async function runVerificationAnimation(){
   for(let i=0;i<letters.length;i++){
     letters.forEach((letter,index)=>letter.classList.toggle("done",index<=i));
     status.textContent="Checking Telegram identity… "+letters.slice(0,i+1).map(letter=>letter.textContent).join("");
     await delay(650);
   }
 }
 try{
   // Finish the visible checking sequence before submitting the signed identity.
   // Telegram's Continue message is sent only after server-side verification.
   await runVerificationAnimation();
   status.textContent="Confirming verification with BOT WORLD…";
   const response=await fetch("/api/miniapp/verify",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({ticket:ticket,init_data:webApp.initData})});
   const data=await response.json().catch(()=>({}));
   if(!response.ok||!data.ok)throw new Error(data.error||"Verification failed.");
   letters.forEach(letter=>letter.classList.add("done"));
   card.classList.add("success");heading.textContent="VERIFIED";message.textContent="Your Telegram account has been verified successfully.";status.textContent="Verification complete. Return to Telegram and tap Continue to Bot.";
   await delay(1800);webApp.close();
 }catch(error){fail(error.message||"Verification failed. Please try again.");}
})();
</script></body></html>"""
    return page.replace("__TICKET__", safe_ticket), 200


@app.post("/api/miniapp/verify")
def miniapp_verify_api():
    payload = request.get_json(silent=True) or {}
    ticket = str(payload.get("ticket") or "")
    init_data = str(payload.get("init_data") or "")
    if not ticket or not init_data:
        return jsonify({"ok": False, "error": "Missing verification information."}), 400

    ticket_hash = hashlib.sha256(ticket.encode()).hexdigest()
    session = MiniAppVerificationSession.query.filter_by(ticket_hash=ticket_hash).with_for_update().first()
    now = datetime.now(timezone.utc)
    if not session or session.completed_at or session.expires_at <= now:
        return jsonify({"ok": False, "error": "This verification link has expired. Return to the bot for a new link."}), 410
    bot_record = db.session.get(CreatedBot, session.bot_id)
    if not bot_record or bot_record.deleted:
        return jsonify({"ok": False, "error": "The created bot is no longer available."}), 404
    try:
        child_token = decrypt_token(bot_record.encrypted_token)
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        received_hash = parsed.pop("hash", None)
        auth_date = int(parsed.get("auth_date", "0"))
        now_ts = int(now.timestamp())
        if not received_hash or auth_date <= 0 or auth_date > now_ts + 30 or now_ts - auth_date > 600:
            raise ValueError("Telegram session expired. Reopen the verification button.")
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", child_token.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            raise ValueError("Telegram identity could not be authenticated.")
        telegram_user = json.loads(parsed.get("user", "{}"))
        if int(telegram_user.get("id") or 0) != int(session.telegram_id):
            raise ValueError("This verification link belongs to a different Telegram account.")
        # Persist verification before sending the Continue button so a fast tap
        # cannot race the database commit in the callback handler.
        session.verified_at = now
        db.session.commit()
        telegram_request("sendMessage", child_token, {
            "chat_id": int(session.telegram_id),
            "text": "✅ You have been verified.\n\nTap Continue to Bot to open the main menu.",
            "reply_markup": {
                "inline_keyboard": [[{
                    "text": "➡️ Continue to Bot",
                    "callback_data": "join:verified:" + ticket
                }]]
            }
        })
    except (ValueError, TypeError, json.JSONDecodeError, InvalidToken, RuntimeError) as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc) or "Verification failed."}), 401
    except Exception:
        db.session.rollback()
        app.logger.exception("Could not send the verification result to Telegram")
        return jsonify({"ok": False, "error": "Telegram could not receive the verification result. Please reopen the button."}), 502

    return jsonify({"ok": True, "message": "Telegram identity verified."}), 200


@app.get("/api/status")
def status():
    return jsonify({
        "ok": True,
        "service": "Botworld",
        "database": "configured",
        "mini_app": True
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



@app.get("/api/miniapp/statistics")
@require_user
def miniapp_statistics(user):
    total_users = User.query.count()
    total_bots = CreatedBot.query.count()
    active_bots = CreatedBot.query.filter_by(active=True, deleted=False).count()
    deleted_bots = CreatedBot.query.filter_by(deleted=True).count()
    premium_users = User.query.filter(
        User.premium_until.isnot(None),
        User.premium_until > datetime.now(timezone.utc)
    ).count()
    owner = User.query.filter_by(telegram_id=int(OWNER_ID)).first() if OWNER_ID.isdigit() else None
    created_by = (
        "@" + owner.username if owner and owner.username
        else (owner.first_name if owner else "BOT WORLD")
    )
    return jsonify({
        "ok": True,
        "total_users": total_users,
        "total_bots": total_bots,
        "active_bots": active_bots,
        "deleted_bots": deleted_bots,
        "premium_users": premium_users,
        "support_messages": SupportMessage.query.count(),
        "created_by": created_by
    })


@app.get("/api/miniapp/chats")
@require_user
def miniapp_chats(user):
    messages = MiniAppChatMessage.query.order_by(
        MiniAppChatMessage.created_at.desc()
    ).limit(100).all()
    messages.reverse()
    return jsonify({
        "ok": True,
        "current_user_id": user.telegram_id,
        "messages": [{
            "telegram_id": row.telegram_id,
            "first_name": row.first_name,
            "message": row.message,
            "created_at": row.created_at.isoformat()
        } for row in messages]
    })


@app.post("/api/miniapp/chats")
@require_user
def miniapp_send_chat(user):
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message or len(message) > 1500:
        return jsonify({"ok": False, "error": "Enter a message of up to 1500 characters."}), 400
    row = MiniAppChatMessage(
        telegram_id=user.telegram_id,
        first_name=user.first_name or "Owner",
        message=message
    )
    db.session.add(row)
    db.session.commit()
    return jsonify({"ok": True, "message": "Message sent."})


def ai_creation_safety_error(instruction):
    """Block clearly fraudulent or excluded Telegram-bot requests before AI planning."""
    text = re.sub(r"\s+", " ", str(instruction or "")).strip().lower()

    fraud_patterns = [
        r"\b(fake|faked|forged|fabricat\w*)\b.{0,45}\b(bank|payment|transfer|receipt|transaction|proof|alert|balance)\b",
        r"\b(bank|payment|transfer|transaction)\b.{0,45}\b(fake|faked|forged|fabricat\w*)\b",
        r"\bflash(ing)?\b.{0,35}\b(bank|money|funds|payment|transfer|alert)\b",
        r"\b(fake|forged|fabricated)\b.{0,35}\b(alert|receipt|proof|confirmation)\b",
        r"\b(make|show|display|generate)\b.{0,45}\b(payment|transfer)\b.{0,35}\b(successful|completed|paid)\b.{0,35}\b(without|when no|even though no)\b",
    ]
    if any(re.search(pattern, text) for pattern in fraud_patterns):
        return "I can’t create fake bank alerts, fake transfers, forged receipts, fake balances, or payment confirmations that mislead people. I can help build a legitimate payment bot that verifies real transactions."

    withdrawal_terms = bool(re.search(r"\b(withdraw\w*|payout\w*)\b", text))
    refusal_terms = bool(re.search(r"\b(not paying|won't pay|will not pay|never pay|no payout|don't pay|do not pay|not send.{0,25}anyone|send.{0,20}nowhere|goes nowhere)\b", text))
    if withdrawal_terms and refusal_terms:
        return "I can’t create a withdrawal flow that collects requests while intentionally hiding them and never paying users. A legitimate withdrawal bot must clearly explain its process and handle requests truthfully."

    excluded_patterns = [
        (r"\b(bot creator|create bots|bot making platform|bot builder platform)\b",
         "AI Creation builds Telegram service bots, not bot-creator platforms."),
        (r"\b(group management|group moderation|anti.?spam group|welcome group bot|group admin bot)\b",
         "Group-management and group-moderation bots are outside BOT WORLD AI Creation’s scope."),
        (r"\b(ad bot|advertising bot|spam bot|mass dm|bulk dm|unsolicited messages)\b",
         "Advertising, spam, and unsolicited-messaging bots are not supported."),
        (r"\b(mini.?app|web.?app)\b",
         "AI Creation currently builds Telegram bots only; Mini Apps and Web Apps are not supported."),
    ]
    for pattern, message in excluded_patterns:
        if re.search(pattern, text):
            return message
    return None


@app.post("/api/miniapp/ai/create")
@require_user
def miniapp_ai_create(user):
    data = request.get_json(silent=True) or {}
    try:
        bot_id = int(data.get("bot_id", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Select a valid connected bot."}), 400
    instruction = str(data.get("instruction") or "").strip()
    if not instruction or len(instruction) > 4000:
        return jsonify({"ok": False, "error": "Enter an instruction of up to 4000 characters."}), 400
    safety_error = ai_creation_safety_error(instruction)
    if safety_error:
        app.logger.warning("AI Creation blocked an unsafe or out-of-scope request for owner %s", user.id)
        return jsonify({"ok": False, "error": safety_error}), 422
    selected_bot = CreatedBot.query.filter_by(id=bot_id, owner_id=user.id, deleted=False).first()
    if not selected_bot:
        return jsonify({"ok": False, "error": "That bot is not connected to your owner account."}), 404
    if not selected_bot.active:
        return jsonify({"ok": False, "error": "Resume this bot before applying AI instructions."}), 409
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if not groq_key:
        return jsonify({"ok": False, "error": "Add GROQ_API_KEY to the hosting environment to enable AI Creation."}), 503
    system_prompt = """
You are BOT WORLD AI Creation's instruction parser. Configure only the selected existing created bot.
Return ONLY JSON: {"supported":true,"summary":"...","start_reply":null or {"enabled":true,"text":"exact reply"},"keyword_replies":null or [{"trigger":"phrase","reply":"exact reply","match":"contains"}],"command_replies":null or [{"command":"info","reply":"exact reply"}],"custom_pages":null or [{"slug":"about","button":"About Us","title":"About Us","text":"page content"}]}.
Null means the user did not ask to change that category. A non-null category replaces that category's saved AI rules; custom_pages=[] clears AI-created pages.
Support: custom welcome text sent after normal BOT WORLD /start channel verification succeeds; keyword/phrase auto-replies to ordinary text; custom slash commands such as /info; and up to 12 useful information pages reachable from the bot's main menu. Pages can form FAQ/help centres, business/service information menus, product or service catalogues, course/lesson libraries, travel guides, and other informational Telegram bot experiences. Each page has a short unique slug, button label, title and exact text. Do not claim to create checkout, bookings, payments, databases, or external integrations through pages alone.
Preserve the user's exact wording. Start text and replies 1-3000 chars. Max 20 keyword rules, 20 custom commands and 12 custom pages. Trigger 1-80 chars. Match is "contains" unless exact matching is requested. Command names are lowercase letters, digits or underscore, 1-32 chars, without slash. Page slug is lowercase letters, digits or underscore, 1-24 chars; button 1-32 chars; title 1-80 chars; text 1-2000 chars.
Never override /start or /admin, BOT WORLD's required-channel checks, menus, creator/admin workflows or payments. Never generate or execute code, request passwords/tokens, or add spam/dangerous features.
STRICT SAFETY AND SCOPE: Refuse fake bank alerts, fake transfers, forged receipts, fake payment proofs, fake balances, simulated successful payments, and withdrawal systems that deliberately collect requests without a real disclosed payout process. Refuse scams, impersonation, credential theft, deception, and misleading financial claims. Legitimate payment bots are allowed only when transactions are genuinely verified and fees, payout methods, processing status, and limitations are transparent. Build Telegram bots only: do not create Mini Apps/Web Apps, bot-creator platforms, group-management/moderation bots, advertising bots, spam bots, or unsolicited bulk-messaging tools. For any unsafe or excluded request return supported=false and explain briefly.
For unsupported requests return {"supported":false,"summary":"why no change can be made","start_reply":null,"keyword_replies":null,"command_replies":null,"custom_pages":null}.
"""
    try:
        response = requests.post("https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer " + groq_key, "Content-Type": "application/json"},
            json={"model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
                  "temperature": 0.1, "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": system_prompt},
                               {"role": "user", "content": instruction}]}, timeout=35)
        response.raise_for_status()
        plan = json.loads(response.json()["choices"][0]["message"]["content"])
    except requests.RequestException:
        app.logger.exception("Groq AI Creation request failed")
        return jsonify({"ok": False, "error": "Groq could not process the instruction. Check the API key, model and hosting logs."}), 502
    except (KeyError, IndexError, TypeError, ValueError):
        app.logger.exception("Groq returned an invalid AI Creation response")
        return jsonify({"ok": False, "error": "AI returned an invalid configuration. Please try again."}), 502
    if not isinstance(plan, dict) or plan.get("supported") is not True:
        explanation = plan.get("summary") if isinstance(plan, dict) else None
        return jsonify({"ok": False, "error": str(explanation or "This instruction is not supported yet. No changes were made.")[:500]}), 422
    start_reply, keyword_replies, command_replies, custom_pages = plan.get("start_reply"), plan.get("keyword_replies"), plan.get("command_replies"), plan.get("custom_pages")
    if start_reply is not None and (not isinstance(start_reply, dict) or start_reply.get("enabled") is not True or not isinstance(start_reply.get("text"), str) or not start_reply["text"].strip() or len(start_reply["text"]) > 3000):
        return jsonify({"ok": False, "error": "AI returned an invalid start reply. No changes were made."}), 422
    if keyword_replies is not None:
        if not isinstance(keyword_replies, list) or len(keyword_replies) > 20:
            return jsonify({"ok": False, "error": "AI returned invalid keyword rules. No changes were made."}), 422
        for rule in keyword_replies:
            if not isinstance(rule, dict) or not isinstance(rule.get("trigger"), str) or not rule["trigger"].strip() or len(rule["trigger"]) > 80 or not isinstance(rule.get("reply"), str) or not rule["reply"].strip() or len(rule["reply"]) > 3000 or rule.get("match", "contains") not in ("contains", "exact"):
                return jsonify({"ok": False, "error": "A keyword rule was invalid. No changes were made."}), 422
    if command_replies is not None:
        if not isinstance(command_replies, list) or len(command_replies) > 20:
            return jsonify({"ok": False, "error": "AI returned invalid command rules. No changes were made."}), 422
        for rule in command_replies:
            if not isinstance(rule, dict) or not isinstance(rule.get("command"), str) or not re.fullmatch(r"[a-z0-9_]{1,32}", rule["command"].lower()) or rule["command"].lower() in ("start", "admin") or not isinstance(rule.get("reply"), str) or not rule["reply"].strip() or len(rule["reply"]) > 3000:
                return jsonify({"ok": False, "error": "A custom command was invalid or conflicts with BOT WORLD. No changes were made."}), 422
    if custom_pages is not None:
        if not isinstance(custom_pages, list) or len(custom_pages) > 12:
            return jsonify({"ok": False, "error": "AI returned invalid custom pages. No changes were made."}), 422
        seen_slugs = set()
        for page in custom_pages:
            if (not isinstance(page, dict)
                or not isinstance(page.get("slug"), str)
                or not re.fullmatch(r"[a-z0-9_]{1,24}", page["slug"])
                or page["slug"] in seen_slugs
                or not isinstance(page.get("button"), str) or not page["button"].strip() or len(page["button"]) > 32
                or not isinstance(page.get("title"), str) or not page["title"].strip() or len(page["title"]) > 80
                or not isinstance(page.get("text"), str) or not page["text"].strip() or len(page["text"]) > 2000):
                return jsonify({"ok": False, "error": "A custom page was invalid. No changes were made."}), 422
            seen_slugs.add(page["slug"])
    if start_reply is None and keyword_replies is None and command_replies is None and custom_pages is None:
        return jsonify({"ok": False, "error": "No supported bot change was found. No changes were made."}), 422
    config = BotConfiguration.query.filter_by(bot_id=selected_bot.id).first()
    if not config:
        config = BotConfiguration(bot_id=selected_bot.id, settings={})
        db.session.add(config)
    settings = dict(config.settings or {}) if isinstance(config.settings, dict) else {}
    workflow = dict(settings.get("ai_creation_workflow") or {})
    workflow["enabled"] = True
    if start_reply is not None:
        workflow["start_reply"] = {"enabled": True, "text": start_reply["text"].strip()}
    if keyword_replies is not None:
        workflow["keyword_replies"] = [{"trigger": x["trigger"].strip(), "reply": x["reply"].strip(), "match": x.get("match", "contains")} for x in keyword_replies]
    if command_replies is not None:
        workflow["command_replies"] = [{"command": x["command"].lower().lstrip("/"), "reply": x["reply"].strip()} for x in command_replies]
    if custom_pages is not None:
        workflow["custom_pages"] = [{"slug": x["slug"], "button": x["button"].strip(), "title": x["title"].strip(), "text": x["text"].strip()} for x in custom_pages]
    workflow["updated_at"] = datetime.now(timezone.utc).isoformat()
    settings["ai_creation_workflow"] = workflow
    config.settings = settings
    db.session.commit()
    return jsonify({"ok": True, "message": "Instruction applied to the selected bot.", "summary": str(plan.get("summary") or "The selected bot's reply settings have been updated.")[:500]})


@app.get("/api/miniapp/history")
@require_user
def miniapp_history(user):
    return jsonify({"ok": True, "items": []})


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



@app.get("/api/bots/<int:bot_id>/token")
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
        return jsonify({"ok": True, "token": decrypt_token(bot.encrypted_token)})
    except (RuntimeError, ValueError):
        app.logger.exception("Could not reveal token for bot %s", bot_id)
        return jsonify({"ok": False, "error": "The saved bot token could not be decrypted."}), 500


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

    existing = CreatedBot.query.filter_by(
        bot_id=int(telegram_bot["id"])
    ).first()

    if existing:
        # A Telegram bot ID is globally unique. Only its original BOT WORLD
        # owner may reconnect it; never transfer another user's bot record.
        if existing.owner_id != user.id:
            return jsonify({
                "ok": False,
                "error": "This bot is already connected to another BOT WORLD account."
            }), 409

        was_disconnected = bool(existing.deleted or not existing.active)
        existing.name = telegram_bot.get("first_name", "Bot")
        existing.username = telegram_bot.get("username") or existing.username
        existing.encrypted_token = encrypt_token(token)
        existing.deleted = False
        existing.active = True

        # Keep all existing bot settings and user data. Create only a missing
        # configuration row for records created by older BOT WORLD versions.
        configuration = BotConfiguration.query.filter_by(bot_id=existing.id).first()
        if not configuration:
            db.session.add(BotConfiguration(bot_id=existing.id, settings={}))

        db.session.commit()
        return jsonify({
            "ok": True,
            "message": (
                "Bot reconnected successfully."
                if was_disconnected else "Bot is already connected."
            ),
            "reconnected": was_disconnected,
            "bot": bot_to_dict(existing)
        })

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

    return jsonify({
        "ok": True,
        "message": "Bot connected successfully.",
        "reconnected": False,
        "bot": bot_to_dict(bot)
    })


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
            "active": bot.active
        }
    })


# --------------------------------------------------
# SUPPORT
# --------------------------------------------------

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

    return jsonify({
        "ok": True,
        "message": "Reply saved."
    })


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

def initialize_database():
    """
    Initialize schema once at a time across the Telegram polling process
    and Gunicorn web process. PostgreSQL advisory locking prevents both
    processes from racing to create the same SERIAL sequences/tables.
    """
    lock_connection = None
    lock_cursor = None

    try:
        if db.engine.dialect.name == "postgresql":
            lock_connection = db.engine.raw_connection()
            lock_cursor = lock_connection.cursor()
            lock_cursor.execute("SELECT pg_advisory_lock(%s)", (724190262,))

        db.create_all()

        # Safe additive migrations for databases created by earlier BOT WORLD versions.
        from sqlalchemy import inspect
        inspector = inspect(db.engine)
        migrations = {
            "user": {
                "banned": "BOOLEAN NOT NULL DEFAULT FALSE",
                "ban_reason": "TEXT",
                "premium_activated_by": "BIGINT"
            },
            "created_bot": {
                "was_active_before_ban": "BOOLEAN NOT NULL DEFAULT FALSE"
            },
            "bot_user": {
                "channel_verified": "BOOLEAN NOT NULL DEFAULT FALSE",
                "identity_verified": "BOOLEAN NOT NULL DEFAULT FALSE",
                "menu_message_id": "BIGINT",
                "menu_chat_id": "BIGINT"
            },
            "bot_withdrawal": {
                "admin_message_id": "BIGINT",
                "admin_chat_id": "BIGINT"
            },
            "gift_code_redemption": {
                "telegram_id": "BIGINT"
            },
            "gift_code": {
                "bot_id": "INTEGER REFERENCES created_bot(id)"
            }
        }
        for table_name, columns in migrations.items():
            existing = {column["name"] for column in inspector.get_columns(table_name)}
            for column_name, sql_type in columns.items():
                if column_name not in existing:
                    with db.engine.begin() as connection:
                        preparer = connection.dialect.identifier_preparer
                        quoted_table = preparer.quote(table_name)
                        quoted_column = preparer.quote(column_name)
                        connection.exec_driver_sql(
                            f"ALTER TABLE {quoted_table} ADD COLUMN {quoted_column} {sql_type}"
                        )

        # Backfill the Telegram identity for redemptions created before this
        # version, then enforce one use per Telegram account across all bots.
        if "gift_code_redemption" in inspect(db.engine).get_table_names():
            with db.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE gift_code_redemption "
                    "SET telegram_id = (SELECT bot_user.telegram_id FROM bot_user "
                    "WHERE bot_user.id = gift_code_redemption.bot_user_id) "
                    "WHERE telegram_id IS NULL"
                )
                connection.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_gift_code_telegram_user "
                    "ON gift_code_redemption (gift_code_id, telegram_id)"
                )
    finally:
        if lock_cursor is not None:
            try:
                lock_cursor.execute("SELECT pg_advisory_unlock(%s)", (724190262,))
            finally:
                lock_cursor.close()
        if lock_connection is not None:
            lock_connection.close()


with app.app_context():
    initialize_database()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
