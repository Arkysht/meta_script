import os

# Токены и API ключи (лучше хранить в переменных окружения, но для теста можно вставить строкой)

FB_APP_ID = "0000000000000000"
FB_APP_SECRET = "00000000000000000000000000000000"
FB_ACCESS_TOKEN = "000000000000000000000000000000000000000000000000"

GOOGLE_SERVICE_ACCOUNT_FILE = "0000000000000000.json"


# Telegram-бот (tg_bot.py)
TELEGRAM_BOT_TOKEN = "0000000000:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"  # токен от @BotFather
# Кому можно пользоваться ботом. Свой ID можно узнать, написав боту /id
TELEGRAM_ALLOWED_USER_IDS = [123456789]

# Где хранится список кабинетов (редактируется ботом)
ACCOUNTS_FILE = "data/accounts.json"
