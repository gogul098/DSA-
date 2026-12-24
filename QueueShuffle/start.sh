#!/bin/bash
# Replit launcher (see .replit): start Redis for the Channels layer, create
# the SQLite tables if needed, then serve HTTP and WebSockets with Daphne.
# Every variable below can be overridden from the environment.
set -euo pipefail

export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
export DJANGO_ALLOWED_HOSTS="${DJANGO_ALLOWED_HOSTS:-.replit.dev,.repl.co,.replit.app,localhost,127.0.0.1}"
export DJANGO_CSRF_TRUSTED_ORIGINS="${DJANGO_CSRF_TRUSTED_ORIGINS:-https://*.replit.dev,https://*.repl.co,https://*.replit.app}"

redis-server --daemonize yes --port 6379

sleep 2

python manage.py migrate --noinput

exec daphne -b 0.0.0.0 -p "${PORT:-5000}" healthnav.asgi:application
