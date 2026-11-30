"""
Хранилище списка рекламных кабинетов.

Кабинеты хранятся в JSON-файле (по умолчанию data/accounts.json), чтобы их
можно было безопасно редактировать из Telegram-бота. Формат каждой записи
тот же, что был в accounts_config.py (ACCOUNTS).

Если JSON-файла ещё нет, но есть старый accounts_config.py, список
берётся оттуда и при первом сохранении переносится в JSON. После переноса
accounts_config.py больше не читается.

Путь к файлу можно поменять переменной окружения ACCOUNTS_FILE или
константой ACCOUNTS_FILE в config.py.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from typing import Any

try:
    import config as _config
except ImportError:  # pragma: no cover - config обязателен для боевого запуска
    _config = None

DEFAULT_ACCOUNTS_FILE = os.path.join("data", "accounts.json")

ACCOUNT_ID_RE = re.compile(r"^(act_)?(\d{6,})$")
SPREADSHEET_URL_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})")
SPREADSHEET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{20,}$")


def accounts_file_path() -> str:
    return (
        os.environ.get("ACCOUNTS_FILE")
        or getattr(_config, "ACCOUNTS_FILE", None)
        or DEFAULT_ACCOUNTS_FILE
    )


def _load_legacy_accounts() -> list[dict[str, Any]] | None:
    try:
        from accounts_config import ACCOUNTS  # type: ignore[import-not-found]
    except ImportError:
        return None
    return copy.deepcopy(ACCOUNTS)


def load_accounts() -> list[dict[str, Any]]:
    """Читает список кабинетов: из JSON, иначе из старого accounts_config.py, иначе пустой список."""
    path = accounts_file_path()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError(f"{path}: ожидается JSON-список кабинетов")
        return data

    legacy = _load_legacy_accounts()
    return legacy if legacy is not None else []


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    """Атомарно записывает список кабинетов (через временный файл и rename)."""
    path = accounts_file_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(prefix=".accounts-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(accounts, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


# ----------------------------- Разбор ввода -----------------------------


def normalize_account_id(value: str) -> str:
    """'123456', 'act_123456', ссылка из Ads Manager с act=123456 -> 'act_123456'. ValueError, если не похоже."""
    text = str(value).strip()
    url_match = re.search(r"[?&]act=(\d{6,})", text)
    if url_match:
        return f"act_{url_match.group(1)}"
    text = text.replace(" ", "")
    match = ACCOUNT_ID_RE.match(text)
    if not match:
        raise ValueError(
            "Не похоже на ID рекламного кабинета. Нужны только цифры (не меньше 6), "
            "можно с префиксом act_, например act_1234567890"
        )
    return f"act_{match.group(2)}"


def parse_spreadsheet_id(value: str) -> str:
    """Принимает ID таблицы или полную ссылку на неё. ValueError, если не похоже."""
    text = str(value).strip()
    url_match = SPREADSHEET_URL_RE.search(text)
    if url_match:
        return url_match.group(1)
    if SPREADSHEET_ID_RE.match(text):
        return text
    raise ValueError(
        "Не похоже на ID Google-таблицы. Пришлите ссылку на таблицу целиком "
        "или часть ссылки между /d/ и /edit"
    )


def parse_keywords(value: str) -> list[str]:
    """'barber, барбер' -> ['barber', 'барбер']. Пустые элементы отбрасываются."""
    keywords = [kw.strip() for kw in re.split(r"[,\n;]", str(value))]
    keywords = [kw for kw in keywords if kw]
    if not keywords:
        raise ValueError("Нужно хотя бы одно ключевое слово")
    return keywords


# ----------------------------- Поиск -----------------------------


def find_account_index(accounts: list[dict[str, Any]], fb_account_id: str) -> int | None:
    wanted = normalize_account_id(fb_account_id)
    for i, acc in enumerate(accounts):
        try:
            if normalize_account_id(acc["fb_account_id"]) == wanted:
                return i
        except (KeyError, ValueError):
            continue
    return None


def account_spreadsheet_ids(acc: dict[str, Any]) -> list[str]:
    if "services" in acc:
        return [s["spreadsheet_id"] for s in acc["services"] if s.get("spreadsheet_id")]
    return [acc["spreadsheet_id"]] if acc.get("spreadsheet_id") else []


def spreadsheet_url(spreadsheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"


def service_account_email() -> str | None:
    """Email сервисного аккаунта Google из JSON-ключа (его нужно добавить в таблицу редактором)."""
    key_file = getattr(_config, "GOOGLE_SERVICE_ACCOUNT_FILE", None)
    if not key_file or not os.path.exists(key_file):
        return None
    try:
        with open(key_file, encoding="utf-8") as f:
            return json.load(f).get("client_email")
    except (OSError, ValueError):
        return None
