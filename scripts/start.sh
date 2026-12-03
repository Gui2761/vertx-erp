#!/bin/sh
set -eu
# Nunca gera migrations. Quando Fly release_command já aplicou migrate_locked, SKIP_MIGRATE_ON_START=1 evita repetição.
if [ "${SKIP_MIGRATE_ON_START:-0}" != "1" ]; then
  python manage.py migrate_locked --noinput
fi
exec gunicorn tecnolmed.asgi:application --config gunicorn.conf.py
