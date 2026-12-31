# BOT WORLD

BOT WORLD is a Telegram bot-creation platform built with Flask, SQLAlchemy, python-telegram-bot, PostgreSQL and a background AI worker.

## Services

- **Platform bot:** creator registration, required-channel verification, account details, bot connection, Premium, support, and the platform owner panel.
- **Created-bot runtime:** each connected bot has its own webhook, owner/admin controls, task and reward configuration, referrals, bonuses, gift codes, withdrawals, channel settings, and user data.
- **Mini App:** currently restricted server-side to the platform owner for private testing. Other accounts receive the Coming Soon screen.
- **AI projects:** separate project conversations and generated file versions; Telegram bot configuration; website and Mini App generation; image uploads; voice dictation and voice-note transcription; queued retries when AI capacity is temporarily unavailable.
- **Publishing:** each website project receives its own public BOT WORLD URL. Mini App menu-button setup is attempted when a bot is connected.
- **Safety and security:** encrypted bot tokens, Telegram initData validation, owner checks on private APIs, per-bot data isolation, webhook secret tokens, duplicate-update protection, and safeguards against disallowed project types.

## Required environment variables

Set these in the hosting provider's secret/environment settings. Do not commit real values to GitHub.

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | BOT WORLD creator bot token |
| `OWNER_TELEGRAM_ID` | Platform owner's Telegram numeric ID |
| `DATABASE_URL` | PostgreSQL connection string |
| `SECRET_KEY` | Flask session/security secret |
| `FERNET_KEY` | Encryption key for connected bot tokens |
| `GROQ_API_KEY` | Groq API key for AI and transcription |
| `WEBHOOK_BASE_URL` | Public HTTPS base URL used for created-bot webhooks |
| `PUBLIC_BASE_URL` | Public HTTPS base URL used for published projects |
| `MINI_APP_URL` | BOT WORLD Mini App URL for owner testing |
| `DEFAULT_CURRENCY` | Platform default currency (NGN by default) |
| `DEFAULT_WITHDRAWAL_MINIMUM` | Default minimum withdrawal; zero disables until configured |
| `DEFAULT_WITHDRAWAL_MAXIMUM` | Default maximum withdrawal; zero disables until configured |
| `SUPPORT_USERNAME` | BOT WORLD support contact username |

Generate a Fernet key once and keep it stable across deployments:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Changing the Fernet key later prevents previously stored bot tokens from being decrypted.

## Runtime

The Render Blueprint is in `render.yaml`. The startup command initializes the database before starting the creator bot, AI worker and Gunicorn web process. The `/health` endpoint is used for health checks.

The central bot must be able to check membership in both required channels. Give it the channel permissions needed for membership verification.

## Tests

Run:

```bash
python -m compileall -q app.py static/bot.py worker.py tests
python -m unittest discover -s tests -v
```

The GitHub Actions workflow also checks Python compilation, platform tests, and JavaScript syntax. Real Telegram webhook delivery, channel membership, Groq quota behavior and public hosting still require deployment-level verification.
