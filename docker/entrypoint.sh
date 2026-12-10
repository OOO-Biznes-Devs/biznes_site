#!/bin/sh
set -e
# Миграции применяются при каждом старте (идемпотентно).
if [ "${RUN_MIGRATIONS:-1}" = "1" ]; then
  alembic upgrade head
fi
exec "$@"
