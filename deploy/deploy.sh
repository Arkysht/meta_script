#!/usr/bin/env bash
# Обновление meta_script на сервере. Запуск из папки репозитория:
#     ./deploy/deploy.sh
#
# Забирает свежий код, пересобирает образ, удаляет старые контейнеры и создаёт новые:
#   meta_script_bot_1  — ежедневная выгрузка (только создаётся; запускает cron:
#                        0 8 * * * docker start -a meta_script_bot_1)
#   meta_script_tg_bot — Telegram-бот (запускается и работает постоянно)

set -euo pipefail
cd "$(dirname "$0")/.."

mkdir -p /opt/meta_ads_bots/meta_script_data/data

git pull --ff-only
docker compose build
docker rm -f meta_script_bot_1 meta_script_tg_bot 2>/dev/null || true
docker compose up --no-start my_script
docker compose up -d tg_bot

docker ps -a --filter name=meta_script
