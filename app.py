import os
import secrets
from datetime import datetime, timezone

from cryptography.fernet import Fernet
from flask import Flask, jsonify, send_from_directory
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import UniqueConstraint, Index
from sqlalchemy.exc import IntegrityError


app = Flask(__name__, static_folder="static", static_url_path="/static")

database_url = os.getenv("DATABASE_URL", "").strip()

if database_url.startswith("postgres://"):
    database_url = database_url.replace(
        "postgres://", "postgresql+psycopg://", 1
    )
elif database_url.startswith("postgresql://"):
    database_url = database_url.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )

app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SQLALCHEMY_DATABASE_URI=database_url or "sqlite:///botworld_dev.db",
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={
        "pool_pre_ping": True,
        "pool_recycle": 300,
    },
    JSON_SORT_KEYS=False,
)

db = SQLAlchemy(app)


# =========================
# DATABASE MODELS
# =========================

class User(db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    telegram_id = db.Column(
        db.BigInteger, unique=True, nullable=False, index=True
    )
    special_id = db.Column(
        db.String(8), unique=True, nullable=False, index=True
    )
    username = db.Column(db.String(100))
    first_name = db.Column(db.String(150))
    premium_until = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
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
    __tablename__ = "created_bots"

    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(
        db.Integer, db.ForeignKey("users.id"), nullable=False
    )
    bot_id = db.Column(db.BigInteger, unique=True, nullable=False)
    bot_name = db.Column(db.String(150), nullable=False)
    bot_username = db.Column(
        db.String(100), unique=True, nullable=False
    )
    encrypted_token = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    is_deleted = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    owner = db.relationship("User", backref="created_bots")


class BotConfiguration(db.Model):
    __tablename__ = "bot_configurations"

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        unique=True,
        nullable=False,
    )
    configuration = db.Column(db.JSON, default=dict, nullable=False)
    premium_configuration = db.Column(
        db.JSON, default=dict, nullable=False
    )
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class BotAdmin(db.Model):
    __tablename__ = "bot_admins"
    __table_args__ = (
        UniqueConstraint("bot_id", "telegram_id", name="uq_bot_admin"),
    )

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    telegram_id = db.Column(db.BigInteger, nullable=False)
    username = db.Column(db.String(100))
    permissions = db.Column(db.JSON, default=dict, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class UserBalance(db.Model):
    __tablename__ = "user_balances"
    __table_args__ = (
        UniqueConstraint("bot_id", "telegram_id", name="uq_user_balance"),
    )

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    telegram_id = db.Column(db.BigInteger, nullable=False)
    balance = db.Column(db.Numeric(18, 2), default=0, nullable=False)
    updated_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class Withdrawal(db.Model):
    __tablename__ = "withdrawals"

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    telegram_id = db.Column(db.BigInteger, nullable=False)
    amount_requested = db.Column(db.Numeric(18, 2), nullable=False)
    fee = db.Column(db.Numeric(18, 2), default=0, nullable=False)
    amount_paid = db.Column(db.Numeric(18, 2), nullable=False)
    status = db.Column(db.String(20), default="pending", nullable=False)
    payment_reference = db.Column(db.String(200))
    decline_reason = db.Column(db.Text)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    decided_at = db.Column(db.DateTime(timezone=True))


class BotTask(db.Model):
    __tablename__ = "bot_tasks"

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    target_url = db.Column(db.Text)
    reward = db.Column(db.Numeric(18, 2), default=0, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)


class BotChannel(db.Model):
    __tablename__ = "bot_channels"
    __table_args__ = (
        UniqueConstraint(
            "bot_id", "channel_type", name="uq_bot_channel_type"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    channel_type = db.Column(db.String(40), nullable=False)
    channel_username = db.Column(db.String(150))
    channel_url = db.Column(db.Text)
    is_required = db.Column(db.Boolean, default=False, nullable=False)


class SupportMessage(db.Model):
    __tablename__ = "support_messages"

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(db.Integer, db.ForeignKey("created_bots.id"))
    sender_telegram_id = db.Column(db.BigInteger, nullable=False)
    recipient_telegram_id = db.Column(db.BigInteger, nullable=False)
    message_text = db.Column(db.Text, nullable=False)
    support_type = db.Column(db.String(30), nullable=False)
    is_read = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class Referral(db.Model):
    __tablename__ = "referrals"
    __table_args__ = (
        UniqueConstraint(
            "bot_id", "referred_telegram_id", name="uq_referral"
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    referrer_telegram_id = db.Column(db.BigInteger, nullable=False)
    referred_telegram_id = db.Column(db.BigInteger, nullable=False)
    reward_paid = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class BotBackup(db.Model):
    __tablename__ = "bot_backups"

    id = db.Column(db.Integer, primary_key=True)
    bot_id = db.Column(
        db.Integer,
        db.ForeignKey("created_bots.id"),
        nullable=False,
    )
    backup_data = db.Column(db.JSON, nullable=False)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    id = db.Column(db.Integer, primary_key=True)
    setting_key = db.Column(
        db.String(100), unique=True, nullable=False
    )
    setting_value = db.Column(db.JSON, nullable=False)


Index(
    "ix_withdrawal_bot_status",
    Withdrawal.bot_id,
    Withdrawal.status,
)
Index("ix_support_recipient", SupportMessage.recipient_telegram_id)


# =========================
# TOKEN ENCRYPTION
# =========================

def get_cipher():
    key = os.getenv("FERNET_KEY", "").strip()

    if not key:
        raise RuntimeError(
            "FERNET_KEY is missing from environment variables."
        )

    return Fernet(key.encode())


def encrypt_token(token):
    return get_cipher().encrypt(token.encode()).decode()


def decrypt_token(encrypted_token):
    return get_cipher().decrypt(encrypted_token.encode()).decode()


# =========================
# SPECIAL USER ID
# =========================

def generate_special_id():
    for _ in range(20):
        candidate = "BW" + str(secrets.randbelow(900000) + 100000)

        if not User.query.filter_by(special_id=candidate).first():
            return candidate

    raise RuntimeError("Could not generate a unique Botworld ID.")


# =========================
# ROUTES
# =========================

@app.get("/")
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/health")
def health():
    try:
        db.session.execute(db.text("SELECT 1"))

        return jsonify({
            "status": "ok",
            "database": "connected",
            "service": "Botworld",
        }), 200

    except Exception:
        db.session.rollback()

        return jsonify({
            "status": "error",
            "database": "unavailable",
            "service": "Botworld",
        }), 503


@app.get("/api/status")
def api_status():
    return jsonify({
        "service": "Botworld",
        "status": "running",
    }), 200


# =========================
# ERROR HANDLERS
# =========================

@app.errorhandler(404)
def not_found(_error):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(405)
def method_not_allowed(_error):
    return jsonify({"error": "Method not allowed"}), 405


@app.errorhandler(IntegrityError)
def database_conflict(_error):
    db.session.rollback()

    return jsonify({
        "error": "A record with those details already exists."
    }), 409


@app.errorhandler(500)
def server_error(_error):
    db.session.rollback()

    return jsonify({"error": "Internal server error"}), 500


# =========================
# INITIAL DATABASE SETUP
# =========================

with app.app_context():
    db.create_all()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", "5000")),
    )
