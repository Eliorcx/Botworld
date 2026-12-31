web: python -c "import app" && (BOTWORLD_SKIP_SCHEMA_INIT=1 python static/bot.py &) && (BOTWORLD_SKIP_SCHEMA_INIT=1 python worker.py &) && gunicorn app:app --workers 1 --threads 4 --timeout 120
