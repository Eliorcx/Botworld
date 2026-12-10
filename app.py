
import os
import secrets
import string
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from cryptography.fernet import Fernet

# ---------------- CONFIGURATION ----------------

app = Flask(__name__)

app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", secrets.token_hex(32))

database_url = os.environ.get("DATABASE_URL", "")
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = database_url or "sqlite:///botworld_dev.db"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db = SQLAlchemy(app)

# Bot tokens are encrypted before storage.
fernet_key = os.environ.get("FERNET_KEY")
cipher = Fernet(fernet_key.encode()) if fernet_key else None


def encrypt_token(token):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured.")
    return cipher.encrypt(token.encode()).decode()


def decrypt_token(token):
    if not cipher:
        raise RuntimeError("FERNET_KEY is not configured.")
    return cipher.decrypt(token.encode()).decode()


# ---------------- DATABASE MODELS ----------------

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(db.String(40), unique=True, nullable=False)
    username = db.Column(db.String(100))
    full_name = db.Column(db.String(200))
    special_id = db.Column(db.String(20), unique=True, nullable=False)
    is_premium = db.Column(db.Boolean, default=False, nullable=False)
    premium_expires_at = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    bots = db.relationship("CreatedBot", backref="creator", lazy=True)


class CreatedBot(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    bot_name = db.Column(db.String(200), nullable=False)
    bot_username = db.Column(db.String(100), nullable=False, unique=True)
    encrypted_token = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    is_deleted = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class BotConfiguration(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), unique=True)
    settings = db.Column(db.JSON, default=dict)


class BotAdmin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    telegram_id = db.Column(db.String(40), nullable=False)
    permissions = db.Column(db.JSON, default=dict)


class SupportMessage(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"))
    sender_id = db.Column(db.String(40), nullable=False)
    recipient_id = db.Column(db.String(40))
    message = db.Column(db.Text, nullable=False)
    reply = db.Column(db.Text)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class Withdrawal(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    user_id = db.Column(db.String(40), nullable=False)
    amount = db.Column(db.Numeric(18, 2), nullable=False)
    fee = db.Column(db.Numeric(18, 2), default=0)
    status = db.Column(db.String(20), default="PENDING")
    reason = db.Column(db.Text)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class UserBalance(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    telegram_id = db.Column(db.String(40), nullable=False)
    balance = db.Column(db.Numeric(18, 2), default=0)


class Referral(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    inviter_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    invited_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    reward_paid = db.Column(db.Boolean, default=False)


class BotTask(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    link = db.Column(db.Text)
    reward = db.Column(db.Numeric(18, 2), default=0)
    auto_approve = db.Column(db.Boolean, default=False)


class BotChannel(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    title = db.Column(db.String(200))
    link = db.Column(db.Text, nullable=False)
    channel_type = db.Column(db.String(40), nullable=False)


class BotBackup(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bot.id"), nullable=False)
    backup_data = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


# ---------------- HELPERS ----------------

def generate_special_id():
    alphabet = string.digits
    while True:
        code = "BW" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not User.query.filter_by(special_id=code).first():
            return code


def premium_is_active(user):
    if not user or not user.is_premium:
        return False

    expiry = user.premium_expires_at
    if not expiry:
        return False

    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    if expiry <= datetime.now(timezone.utc):
        user.is_premium = False
        db.session.commit()
        return False

    return True


# ---------------- ROUTES ----------------

@app.get("/")
def home():
    return jsonify({
        "service": "Botworld",
        "status": "running"
    })


@app.get("/health")
def health():
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "healthy", "database": "connected"})
    except Exception:
        db.session.rollback()
        return jsonify({"status": "error", "database": "unavailable"}), 503


@app.post("/api/users")
def create_user():
    data = request.get_json(silent=True) or {}
    telegram_id = str(data.get("telegram_id", "")).strip()

    if not telegram_id:
        return jsonify({"error": "Telegram ID is required"}), 400

    existing = User.query.filter_by(telegram_id=telegram_id).first()
    if existing:
        return jsonify({
            "message": "Account already exists",
            "special_id": existing.special_id
        })

    user = User(
        telegram_id=telegram_id,
        username=data.get("username"),
        full_name=data.get("full_name"),
        special_id=generate_special_id()
    )

    db.session.add(user)
    db.session.commit()

    return jsonify({
        "message": "Account created",
        "special_id": user.special_id
    }), 201


@app.get("/api/users/<special_id>")
def get_user(special_id):
    user = User.query.filter_by(special_id=special_id.upper()).first()

    if not user:
        return jsonify({"error": "User not found"}), 404

    return jsonify({
        "special_id": user.special_id,
        "username": user.username,
        "full_name": user.full_name,
        "is_premium": premium_is_active(user),
        "premium_expires_at": (
            user.premium_expires_at.isoformat()
            if user.premium_expires_at else None
        ),
        "active_bots": CreatedBot.query.filter_by(
            owner_id=user.id, is_deleted=False, is_active=True
        ).count(),
        "deleted_bots": CreatedBot.query.filter_by(
            owner_id=user.id, is_deleted=True
        ).count()
    })


@app.get("/api/bots")
def list_bots():
    special_id = request.args.get("special_id", "").upper()
    user = User.query.filter_by(special_id=special_id).first()

    if not user:
        return jsonify({"error": "User not found"}), 404

    bots = CreatedBot.query.filter_by(
        owner_id=user.id, is_deleted=False
    ).all()

    return jsonify([
        {
            "id": bot.id,
            "name": bot.bot_name,
            "username": bot.bot_username,
            "active": bot.is_active,
            "created_at": bot.created_at.isoformat()
        }
        for bot in bots
    ])


@app.get("/api/premium/<special_id>")
def premium_status(special_id):
    user = User.query.filter_by(special_id=special_id.upper()).first()

    if not user:
        return jsonify({"error": "User not found"}), 404

    active = premium_is_active(user)

    return jsonify({
        "is_premium": active,
        "expires_at": (
            user.premium_expires_at.isoformat()
            if user.premium_expires_at else None
        )
    })


# ---------------- DATABASE INITIALIZATION ----------------

with app.app_context():
    db.create_all()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
