"""
Telegram-бот для управления выгрузкой Meta Ads -> Google Sheets.

Что умеет (всё через кнопки):
    📋 Кабинеты            — список, карточка кабинета, правка названия / ID /
                             таблицы / своей конверсии, услуги, удаление
    ➕ Добавить кабинет     — пошаговый мастер с проверкой доступа к Meta и таблице
    📅 Заполнить месяц      — backfill пустых дней за выбранный месяц (все кабинеты или один)
    🔄 Обновить последние дни — то же, что делает ежедневный cron
    🩺 Проверить доступы    — есть ли доступ к кабинетам Meta и таблицам
    📖 Как подключить таблицу — инструкция + email сервисного аккаунта

Настройки в config.py (или переменных окружения с теми же именами):
    TELEGRAM_BOT_TOKEN        — токен от @BotFather
    TELEGRAM_ALLOWED_USER_IDS — список Telegram ID, кому разрешено пользоваться ботом.
                                Свой ID можно узнать командой /id в этом боте.

Запуск:
    python tg_bot.py
"""

from __future__ import annotations

import asyncio
import datetime
import html
import logging
import os
import re
import sys
from typing import Any

import gspread
from facebook_business.adobjects.adaccount import AdAccount
from facebook_business.api import FacebookAdsApi
from google.oauth2.service_account import Credentials
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import accounts_store as store
import config

logging.basicConfig(format="%(asctime)s [BOT] [%(levelname)s] %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MAIN_SCRIPT = os.path.join(SCRIPT_DIR, "meta_ads_to_sheets.py")

# Сколько месяцев назад предлагать для backfill (включая текущий)
BACKFILL_MONTHS_CHOICE = 6
# Максимальная длина сообщения Telegram (4096) с запасом
TG_LIMIT = 3800
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

MONTH_NAMES = [
    "", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]

# Одновременно выполняется только один запуск выгрузки
_job_lock = asyncio.Lock()
_gclient: gspread.Client | None = None


# =============================== Настройки ===============================


def _setting(name: str, default: Any = None) -> Any:
    return os.environ.get(name) or getattr(config, name, default)


def allowed_user_ids() -> set[int]:
    raw = _setting("TELEGRAM_ALLOWED_USER_IDS", [])
    if isinstance(raw, str):
        raw = re.split(r"[,\s]+", raw)
    ids = set()
    for value in raw:
        try:
            ids.add(int(str(value).strip()))
        except ValueError:
            continue
    return ids


# =============================== Хелперы UI ===============================


def esc(value: Any) -> str:
    return html.escape(str(value))


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(text, callback_data=data) for text, data in row] for row in rows]
    )


def back_to_menu_kb() -> InlineKeyboardMarkup:
    return kb([("🏠 Главное меню", "m")])


def main_menu_kb() -> InlineKeyboardMarkup:
    return kb(
        [("📋 Кабинеты", "list"), ("➕ Добавить кабинет", "add")],
        [("📅 Заполнить месяц", "bf"), ("🔄 Обновить последние дни", "rf")],
        [("🩺 Проверить доступы", "chk"), ("📖 Как подключить таблицу", "help")],
    )


MAIN_MENU_TEXT = (
    "<b>Meta Ads → Google Sheets</b>\n\n"
    "Выберите действие. Отменить ввод в любой момент: /cancel"
)


async def show(update: Update, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Редактирует сообщение с кнопками, если пришли из кнопки, иначе отправляет новое."""
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(
                text, reply_markup=markup, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW
            )
            return
        except Exception:  # noqa: BLE001 — сообщение могло не измениться или устареть
            pass
    await update.effective_chat.send_message(
        text, reply_markup=markup, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW
    )


def month_choices() -> list[str]:
    """Последние месяцы в формате MM.YYYY, от текущего назад. Текущий — только если в нём есть прошедшие дни."""
    today = datetime.date.today()
    result = []
    year, month = today.year, today.month
    for _ in range(BACKFILL_MONTHS_CHOICE):
        if not (year == today.year and month == today.month and today.day == 1):
            result.append(f"{month:02d}.{year}")
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    return result


def month_label(mm_yyyy: str) -> str:
    month, year = mm_yyyy.split(".")
    return f"{MONTH_NAMES[int(month)]} {year}"


# =============================== Проверки доступа ===============================


def _get_gclient() -> gspread.Client:
    global _gclient
    if _gclient is None:
        creds = Credentials.from_service_account_file(
            config.GOOGLE_SERVICE_ACCOUNT_FILE,
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive"],
        )
        _gclient = gspread.authorize(creds)
    return _gclient


def check_meta_sync(fb_account_id: str) -> tuple[bool, str]:
    try:
        FacebookAdsApi.init(config.FB_APP_ID, config.FB_APP_SECRET, config.FB_ACCESS_TOKEN)
        info = AdAccount(fb_account_id).api_get(fields=["name", "account_status"])
        name = info.get("name", "?")
        status = info.get("account_status")
        note = "" if status in (None, 1) else f" (статус кабинета {status}: не активен)"
        return True, f"✅ Meta: доступ есть — «{esc(name)}»{note}"
    except Exception as e:  # noqa: BLE001
        message = getattr(e, "api_error_message", lambda: None)() or str(e)
        return False, (
            "❌ Meta: нет доступа к кабинету. Проверьте ID и что пользователь/системный "
            f"пользователь, чей токен в config.py, назначен на этот кабинет.\n<i>{esc(message[:300])}</i>"
        )


def check_sheet_sync(spreadsheet_id: str) -> tuple[bool, str]:
    email = store.service_account_email() or "сервисный аккаунт"
    try:
        spreadsheet = _get_gclient().open_by_key(spreadsheet_id)
    except gspread.SpreadsheetNotFound:
        return False, (
            "❌ Таблица: не найдена или нет доступа. Добавьте "
            f"<code>{esc(email)}</code> в таблицу с правами <b>Редактор</b>."
        )
    except gspread.exceptions.APIError as e:
        code = getattr(e.response, "status_code", None)
        if code == 403:
            return False, f"❌ Таблица: нет доступа. Добавьте <code>{esc(email)}</code> с правами <b>Редактор</b>."
        return False, f"❌ Таблица: ошибка Google API ({code}): {esc(str(e)[:200])}"
    except Exception as e:  # noqa: BLE001
        return False, f"❌ Таблица: {esc(str(e)[:300])}"

    lines = [f"✅ Таблица: доступ есть — «{esc(spreadsheet.title)}»"]
    ok = True

    # Есть ли права редактора (через Drive API); если узнать не получилось — молча пропускаем
    try:
        response = _get_gclient().http_client.request(
            "get",
            f"https://www.googleapis.com/drive/v3/files/{spreadsheet_id}",
            params={"fields": "capabilities/canEdit", "supportsAllDrives": True},
        )
        if response.json().get("capabilities", {}).get("canEdit") is False:
            ok = False
            lines[0] = (
                f"⚠️ Таблица «{esc(spreadsheet.title)}» открывается, но только на чтение. "
                f"Дайте <code>{esc(email)}</code> права <b>Редактор</b>."
            )
    except Exception:  # noqa: BLE001
        pass

    today = datetime.date.today()
    current = today.strftime("%m.%Y")
    previous = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%m.%Y")
    titles = {ws.title for ws in spreadsheet.worksheets()}
    if current in titles:
        lines.append(f"✅ Лист <b>{current}</b> есть")
    elif previous in titles:
        lines.append(f"✅ Листа {current} пока нет — скрипт создаст его сам из листа {previous}")
    else:
        ok = False
        lines.append(
            f"⚠️ Нет ни листа <b>{current}</b>, ни {previous}. Создайте вручную лист с именем "
            f"<code>{current}</code> нужной структуры (см. 📖 инструкцию) — дальше скрипт будет создавать листы сам."
        )
    return ok, "\n".join(lines)


async def check_meta(fb_account_id: str) -> tuple[bool, str]:
    return await asyncio.to_thread(check_meta_sync, fb_account_id)


async def check_sheet(spreadsheet_id: str) -> tuple[bool, str]:
    return await asyncio.to_thread(check_sheet_sync, spreadsheet_id)


# =============================== Доступ к боту ===============================


async def is_allowed(update: Update) -> bool:
    user = update.effective_user
    if user and user.id in allowed_user_ids():
        return True
    if update.callback_query:
        await update.callback_query.answer("Нет доступа", show_alert=True)
    elif update.effective_chat:
        await update.effective_chat.send_message(
            "⛔️ У вас нет доступа к этому боту.\n"
            f"Ваш Telegram ID: <code>{user.id if user else '?'}</code> — передайте его администратору, "
            "чтобы он добавил его в TELEGRAM_ALLOWED_USER_IDS.",
            parse_mode=ParseMode.HTML,
        )
    logger.warning("Отказано в доступе: user_id=%s", user.id if user else None)
    return False


# =============================== Карточки ===============================


def _account_or_none(act: str) -> tuple[list[dict[str, Any]], int | None]:
    accounts = store.load_accounts()
    try:
        return accounts, store.find_account_index(accounts, act)
    except ValueError:
        return accounts, None


def _sheet_link(spreadsheet_id: str | None) -> str:
    if not spreadsheet_id:
        return "—"
    return f'<a href="{store.spreadsheet_url(spreadsheet_id)}">открыть</a> (<code>{esc(spreadsheet_id)}</code>)'


def account_card(acc: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    act = acc["fb_account_id"]
    lines = [
        f"<b>{esc(acc.get('name', '—'))}</b>",
        f"ID кабинета: <code>{esc(act)}</code>",
    ]
    rows: list[list[tuple[str, str]]] = []

    if "services" in acc:
        services = acc["services"]
        lines.append(f"Услуг: {len(services)} (кампании делятся по ключевым словам в названии)")
        if not services:
            lines.append("⚠️ Услуг нет — данные этого кабинета никуда не пишутся. Добавьте услугу.")
        for i, svc in enumerate(services):
            rows.append([(f"🧩 {svc.get('name', f'Услуга {i + 1}')}", f"s:{act}:{i}")])
        rows.append([("➕ Добавить услугу", f"sadd:{act}")])
        rows.append([("✏️ Название", f"e:name:{act}"), ("✏️ ID кабинета", f"e:id:{act}")])
    else:
        lines.append(f"Таблица: {_sheet_link(acc.get('spreadsheet_id'))}")
        if acc.get("custom_requests_action_type"):
            lines.append(f"Заявки считаются по: <code>{esc(acc['custom_requests_action_type'])}</code>")
        rows.append([("✏️ Название", f"e:name:{act}"), ("✏️ ID кабинета", f"e:id:{act}")])
        rows.append([("📄 Таблица", f"e:sheet:{act}"), ("🎯 Своя конверсия", f"e:conv:{act}")])

    rows.append([("📅 Заполнить месяц", f"bfa:{act}"), ("🩺 Проверить", f"chk:{act}")])
    rows.append([("🗑 Удалить кабинет", f"del:{act}")])
    rows.append([("⬅️ К списку", "list"), ("🏠 Меню", "m")])
    return "\n".join(lines), kb(*rows)


def service_card(acc: dict[str, Any], index: int) -> tuple[str, InlineKeyboardMarkup]:
    act = acc["fb_account_id"]
    svc = acc["services"][index]
    lines = [
        f"<b>{esc(acc.get('name'))} — {esc(svc.get('name'))}</b>",
        f"ID кабинета: <code>{esc(act)}</code>",
    ]
    if svc.get("is_catch_all"):
        lines.append("Кампании: <b>все остальные</b> (не подошедшие ни под одну другую услугу)")
    else:
        keywords = ", ".join(f"<code>{esc(k)}</code>" for k in svc.get("keywords", []))
        lines.append(f"Ключевые слова в названии кампании: {keywords or '—'}")
    lines.append(f"Таблица: {_sheet_link(svc.get('spreadsheet_id'))}")
    if svc.get("custom_requests_action_type"):
        lines.append(f"Заявки считаются по: <code>{esc(svc['custom_requests_action_type'])}</code>")

    rows = [
        [("✏️ Название", f"se:name:{act}:{index}"), ("📄 Таблица", f"se:sheet:{act}:{index}")],
    ]
    if not svc.get("is_catch_all"):
        rows.append([("🔑 Ключевые слова", f"se:kw:{act}:{index}")])
    rows.append([("🎯 Своя конверсия", f"se:conv:{act}:{index}"), ("🩺 Проверить таблицу", f"schk:{act}:{index}")])
    rows.append([("🗑 Удалить услугу", f"sdel:{act}:{index}")])
    rows.append([("⬅️ К кабинету", f"a:{act}")])
    return "\n".join(lines), kb(*rows)


def accounts_list() -> tuple[str, InlineKeyboardMarkup]:
    accounts = store.load_accounts()
    if not accounts:
        return "Кабинетов пока нет.", kb([("➕ Добавить кабинет", "add")], [("🏠 Меню", "m")])
    rows = [[(f"{acc.get('name', '—')} · {acc['fb_account_id']}", f"a:{acc['fb_account_id']}")] for acc in accounts]
    rows.append([("➕ Добавить кабинет", "add"), ("🏠 Меню", "m")])
    return f"<b>Кабинеты</b> ({len(accounts)}):", kb(*rows)


def instructions_text() -> str:
    email = store.service_account_email()
    email_line = (
        f"<code>{esc(email)}</code>  (нажмите, чтобы скопировать)"
        if email
        else "<i>не удалось прочитать email из JSON-ключа — проверьте GOOGLE_SERVICE_ACCOUNT_FILE</i>"
    )
    current = datetime.date.today().strftime("%m.%Y")
    return (
        "<b>📖 Как подключить новый кабинет и таблицу</b>\n\n"
        "<b>1. ID рекламного кабинета</b>\n"
        "• Откройте Ads Manager нужного кабинета — в адресной строке будет "
        "<code>act=1234567890</code>. Число после <code>act=</code> и есть ID.\n"
        "• Или: Meta Business Suite → Настройки компании → Аккаунты → Рекламные аккаунты → "
        "ID под названием кабинета.\n"
        "• В бота можно прислать число, <code>act_1234567890</code> или ссылку из Ads Manager целиком.\n"
        "• Важно: пользователь (или системный пользователь), чей токен прописан в config.py, "
        "должен быть назначен на этот кабинет, иначе Meta не отдаст данные.\n\n"
        "<b>2. ID Google-таблицы</b>\n"
        "• Откройте таблицу. Ссылка выглядит так:\n"
        "<code>docs.google.com/spreadsheets/d/<b>ЭТО_И_ЕСТЬ_ID</b>/edit#gid=0</code>\n"
        "• ID — часть между <code>/d/</code> и <code>/edit</code>. В бота можно прислать "
        "ссылку целиком — ID вытащится сам.\n\n"
        "<b>3. Доступ сервисного аккаунта к таблице</b>\n"
        "• В таблице нажмите «Настройки доступа» (Share).\n"
        f"• Добавьте email:\n{email_line}\n"
        "• Роль — <b>Редактор</b>. Галочку «Уведомить» можно снять.\n\n"
        "<b>4. Структура таблицы</b>\n"
        f"• Нужен лист с именем текущего месяца: <code>{current}</code> (формат ММ.ГГГГ).\n"
        "• Строка 1 — заголовки, со 2-й строки — дни месяца по порядку (день 1 → строка 2, "
        "день 15 → строка 16), сразу после последнего дня — итоговая строка.\n"
        "• Скрипт заполняет колонки: A — дата, B — расход, C — заявки, K — CPM, "
        "L — охват, M — клики по ссылке, N — все клики. Остальные колонки (формулы) не трогает.\n"
        "• Первый лист создаётся вручную, листы следующих месяцев скрипт создаёт сам.\n\n"
        "<b>5. В боте</b>\n"
        "➕ Добавить кабинет → название → ID кабинета → таблица. Бот сам проверит доступ "
        "к Meta и к таблице. Потом 📅 Заполнить месяц — чтобы залить уже прошедшие дни."
    )


# =============================== Запуск выгрузки ===============================


async def run_script(args: list[str]) -> tuple[int, str]:
    """Запускает meta_ads_to_sheets.py отдельным процессом (он заново читает список кабинетов)."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, MAIN_SCRIPT, *args,
        cwd=SCRIPT_DIR,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode, output.decode("utf-8", errors="replace")


def summarize_run(returncode: int, output: str) -> str:
    lines = output.splitlines()
    written = sum(1 for line in lines if "Записана строка" in line)
    created = sum(1 for line in lines if "дублирую лист" in line)
    problems = [
        re.sub(r"^\S+ \S+ \[(\w+)\] ", r"[\1] ", line)
        for line in lines
        if "[ERROR]" in line or "[WARNING]" in line or line.startswith(("usage:", "meta_ads_to_sheets.py: error"))
        or "Traceback" in line
    ]
    status = "✅ Готово" if returncode == 0 and not any("[ERROR]" in p for p in problems) else "⚠️ Завершено с ошибками"
    text = [f"<b>{status}</b>", f"Записано строк: {written}"]
    if created:
        text.append(f"Создано новых листов месяца: {created}")
    if problems:
        text.append("\n<b>Ошибки и предупреждения:</b>")
        shown = problems[-15:]
        if len(problems) > len(shown):
            text.append(f"<i>…ещё {len(problems) - len(shown)} выше, см. полный лог</i>")
        text.extend(f"• {esc(p[:300])}" for p in shown)
    if returncode != 0 and not problems:
        tail = "\n".join(lines[-10:])
        text.append(f"\nКод выхода {returncode}. Конец лога:\n<pre>{esc(tail[-1500:])}</pre>")
    result = "\n".join(text)
    return result[:TG_LIMIT]


async def run_job(update: Update, args: list[str], title: str) -> None:
    if _job_lock.locked():
        await show(update, "⏳ Уже идёт другой запуск. Дождитесь его окончания.", back_to_menu_kb())
        return
    async with _job_lock:
        await show(update, f"⏳ {title}…\nЭто может занять несколько минут, я пришлю результат.")
        started = datetime.datetime.now()
        logger.info("Запуск: %s (user_id=%s)", args, update.effective_user.id)
        returncode, output = await run_script(args)
        minutes = (datetime.datetime.now() - started).total_seconds() / 60
        summary = f"{esc(title)} — {minutes:.1f} мин.\n\n" + summarize_run(returncode, output)
        await update.effective_chat.send_message(
            summary, parse_mode=ParseMode.HTML, reply_markup=back_to_menu_kb(), link_preview_options=NO_PREVIEW
        )
        if output.strip():
            await update.effective_chat.send_document(
                InputFile(output.encode("utf-8"), filename=f"log_{started:%Y%m%d_%H%M}.txt"),
                caption="Полный лог запуска",
            )


# =============================== Команды ===============================


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_allowed(update):
        return
    context.user_data.pop("flow", None)
    await update.effective_chat.send_message(MAIN_MENU_TEXT, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_allowed(update):
        return
    context.user_data.pop("flow", None)
    await update.effective_chat.send_message("Отменено.", reply_markup=main_menu_kb())


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message(
        f"Ваш Telegram ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML
    )


# =============================== Кнопки ===============================


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_allowed(update):
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    parts = data.split(":")
    action = parts[0]

    # Кнопки, которые продолжают текущий мастер; любая другая кнопка его сбрасывает
    if action not in ("atyp", "styp", "save", "cancel"):
        context.user_data.pop("flow", None)

    handler = BUTTONS.get(action)
    if handler is None:
        await show(update, MAIN_MENU_TEXT, main_menu_kb())
        return
    await handler(update, context, parts[1:])


async def b_menu(update, context, args):
    await show(update, MAIN_MENU_TEXT, main_menu_kb())


async def b_list(update, context, args):
    text, markup = accounts_list()
    await show(update, text, markup)


async def b_account(update, context, args):
    accounts, idx = _account_or_none(args[0])
    if idx is None:
        await b_list(update, context, args)
        return
    text, markup = account_card(accounts[idx])
    await show(update, text, markup)


async def b_service(update, context, args):
    act, index = args[0], int(args[1])
    accounts, idx = _account_or_none(act)
    if idx is None or index >= len(accounts[idx].get("services", [])):
        await b_account(update, context, [act])
        return
    text, markup = service_card(accounts[idx], index)
    await show(update, text, markup)


async def b_help(update, context, args):
    await show(update, instructions_text(), back_to_menu_kb())


# ---------- Добавление кабинета ----------


async def b_add(update, context, args):
    context.user_data["flow"] = {"step": "add_name"}
    await show(update, "➕ <b>Новый кабинет</b>\n\nШаг 1/3. Как назвать кабинет? (например, название клиента)")


async def b_account_type(update, context, args):
    flow = context.user_data.get("flow")
    if not flow or flow.get("step") != "add_type":
        await show(update, MAIN_MENU_TEXT, main_menu_kb())
        return
    if args[0] == "one":
        flow["step"] = "add_sheet"
        await show(
            update,
            "Шаг 3/3. Пришлите ссылку на Google-таблицу (или её ID).\n\n"
            f"Не забудьте добавить в таблицу редактором: <code>{esc(store.service_account_email() or '—')}</code>",
        )
    else:
        # Кабинет с услугами: сохраняем сразу и переходим к добавлению первой услуги
        accounts = store.load_accounts()
        accounts.append({"name": flow["name"], "fb_account_id": flow["act"], "services": []})
        store.save_accounts(accounts)
        logger.info("Добавлен кабинет с услугами %s (user_id=%s)", flow["act"], update.effective_user.id)
        context.user_data["flow"] = {"step": "svc_name", "act": flow["act"], "new_account": True}
        await show(
            update,
            f"✅ Кабинет «{esc(flow['name'])}» добавлен.\n\n"
            "Теперь добавим первую услугу. Как она называется? (например, «Барбер»)",
        )


async def b_save(update, context, args):
    flow = context.user_data.get("flow")
    if not flow or flow.get("step") != "add_confirm":
        await show(update, MAIN_MENU_TEXT, main_menu_kb())
        return
    accounts = store.load_accounts()
    if store.find_account_index(accounts, flow["act"]) is not None:
        context.user_data.pop("flow", None)
        await show(update, "Кабинет с таким ID уже есть.", back_to_menu_kb())
        return
    accounts.append({"name": flow["name"], "fb_account_id": flow["act"], "spreadsheet_id": flow["sheet"]})
    store.save_accounts(accounts)
    logger.info("Добавлен кабинет %s (user_id=%s)", flow["act"], update.effective_user.id)
    context.user_data.pop("flow", None)
    text, markup = account_card(accounts[-1])
    await show(
        update,
        "✅ Кабинет сохранён. Ежедневная выгрузка подхватит его со следующего запуска.\n"
        "Чтобы залить уже прошедшие дни — нажмите 📅 Заполнить месяц.\n\n" + text,
        markup,
    )


async def b_cancel(update, context, args):
    context.user_data.pop("flow", None)
    await show(update, "Отменено.\n\n" + MAIN_MENU_TEXT, main_menu_kb())


# ---------- Услуги ----------


async def b_service_add(update, context, args):
    act = args[0]
    accounts, idx = _account_or_none(act)
    if idx is None:
        await b_list(update, context, [])
        return
    context.user_data["flow"] = {"step": "svc_name", "act": act}
    await show(update, f"🧩 Новая услуга для «{esc(accounts[idx]['name'])}».\n\nКак называется услуга?")


async def b_service_type(update, context, args):
    flow = context.user_data.get("flow")
    if not flow or flow.get("step") != "svc_type":
        await show(update, MAIN_MENU_TEXT, main_menu_kb())
        return
    if args[0] == "all":
        flow["catch_all"] = True
        flow["step"] = "svc_sheet"
        await show(update, "Пришлите ссылку на Google-таблицу для этой услуги (или её ID).")
    else:
        flow["catch_all"] = False
        flow["step"] = "svc_kw"
        await show(
            update,
            "Пришлите ключевые слова через запятую. Кампания попадёт в эту услугу, если в её "
            "названии встречается любое из слов (без учёта регистра).\n\nНапример: <code>barber, барбер</code>",
        )


async def b_service_delete(update, context, args):
    act, index = args[0], int(args[1])
    accounts, idx = _account_or_none(act)
    if idx is None or index >= len(accounts[idx].get("services", [])):
        await b_account(update, context, [act])
        return
    svc = accounts[idx]["services"][index]
    await show(
        update,
        f"Удалить услугу «{esc(svc.get('name'))}» из кабинета «{esc(accounts[idx]['name'])}»?\n"
        "Таблица останется как есть, просто перестанет обновляться.",
        kb([("🗑 Да, удалить", f"sdelok:{act}:{index}"), ("Отмена", f"s:{act}:{index}")]),
    )


async def b_service_delete_ok(update, context, args):
    act, index = args[0], int(args[1])
    accounts, idx = _account_or_none(act)
    if idx is not None and index < len(accounts[idx].get("services", [])):
        removed = accounts[idx]["services"].pop(index)
        store.save_accounts(accounts)
        logger.info("Удалена услуга %s из %s (user_id=%s)", removed.get("name"), act, update.effective_user.id)
    await b_account(update, context, [act])


async def b_service_check(update, context, args):
    act, index = args[0], int(args[1])
    accounts, idx = _account_or_none(act)
    if idx is None or index >= len(accounts[idx].get("services", [])):
        await b_account(update, context, [act])
        return
    await show(update, "🩺 Проверяю таблицу…")
    _, text = await check_sheet(accounts[idx]["services"][index]["spreadsheet_id"])
    await show(update, text, kb([("⬅️ К услуге", f"s:{act}:{index}")]))


# ---------- Правка ----------

EDIT_PROMPTS = {
    "name": "Пришлите новое название.",
    "id": "Пришлите новый ID рекламного кабинета (число, act_… или ссылку из Ads Manager).",
    "sheet": "Пришлите ссылку на Google-таблицу (или её ID).",
    "kw": "Пришлите ключевые слова через запятую (заменят текущие).",
    "conv": (
        "Пришлите action_type своей конверсии, по которой считать «заявки» "
        "(например <code>offsite_conversion.custom.1234567890</code>).\n"
        "Чтобы вернуть автоматический подсчёт — пришлите <code>-</code>."
    ),
}


async def b_edit(update, context, args):
    field, act = args[0], args[1]
    context.user_data["flow"] = {"step": "edit", "field": field, "act": act}
    await show(update, EDIT_PROMPTS[field] + "\n\nОтмена: /cancel")


async def b_service_edit(update, context, args):
    field, act, index = args[0], args[1], int(args[2])
    context.user_data["flow"] = {"step": "edit", "field": field, "act": act, "svc": index}
    await show(update, EDIT_PROMPTS[field] + "\n\nОтмена: /cancel")


# ---------- Удаление кабинета ----------


async def b_delete(update, context, args):
    act = args[0]
    accounts, idx = _account_or_none(act)
    if idx is None:
        await b_list(update, context, [])
        return
    await show(
        update,
        f"Удалить кабинет «{esc(accounts[idx]['name'])}» (<code>{esc(act)}</code>)?\n"
        "Таблицы останутся как есть, просто перестанут обновляться.",
        kb([("🗑 Да, удалить", f"delok:{act}"), ("Отмена", f"a:{act}")]),
    )


async def b_delete_ok(update, context, args):
    act = args[0]
    accounts, idx = _account_or_none(act)
    if idx is not None:
        removed = accounts.pop(idx)
        store.save_accounts(accounts)
        logger.info("Удалён кабинет %s (user_id=%s)", act, update.effective_user.id)
        await show(update, f"🗑 Кабинет «{esc(removed.get('name'))}» удалён.")
    text, markup = accounts_list()
    await update.effective_chat.send_message(text, reply_markup=markup, parse_mode=ParseMode.HTML)


# ---------- Проверка доступов ----------


async def _check_account_text(acc: dict[str, Any]) -> str:
    lines = [f"<b>{esc(acc.get('name'))}</b> · <code>{esc(acc['fb_account_id'])}</code>"]
    _, meta_text = await check_meta(acc["fb_account_id"])
    lines.append(meta_text)
    if "services" in acc:
        if not acc["services"]:
            lines.append("⚠️ Нет услуг — данные никуда не пишутся")
        for svc in acc["services"]:
            _, sheet_text = await check_sheet(svc["spreadsheet_id"])
            lines.append(f"<i>{esc(svc.get('name'))}:</i>\n{sheet_text}")
    else:
        _, sheet_text = await check_sheet(acc["spreadsheet_id"])
        lines.append(sheet_text)
    return "\n".join(lines)


async def b_check(update, context, args):
    if args:
        accounts, idx = _account_or_none(args[0])
        if idx is None:
            await b_list(update, context, [])
            return
        await show(update, "🩺 Проверяю…")
        text = await _check_account_text(accounts[idx])
        await show(update, text, kb([("⬅️ К кабинету", f"a:{args[0]}")]))
        return

    accounts = store.load_accounts()
    if not accounts:
        await show(update, "Кабинетов пока нет.", back_to_menu_kb())
        return
    await show(update, f"🩺 Проверяю {len(accounts)} кабинет(ов)…")
    chunk = ""
    for acc in accounts:
        block = await _check_account_text(acc) + "\n\n"
        if len(chunk) + len(block) > TG_LIMIT:
            await update.effective_chat.send_message(chunk, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW)
            chunk = ""
        chunk += block
    await update.effective_chat.send_message(
        chunk or "—", parse_mode=ParseMode.HTML, reply_markup=back_to_menu_kb(), link_preview_options=NO_PREVIEW
    )


# ---------- Backfill и обновление ----------


async def b_backfill_choose_account(update, context, args):
    accounts = store.load_accounts()
    rows = [[("🌐 Все кабинеты", "bfa:all")]]
    rows += [[(f"{acc.get('name')} · {acc['fb_account_id']}", f"bfa:{acc['fb_account_id']}")] for acc in accounts]
    rows.append([("🏠 Меню", "m")])
    await show(update, "📅 <b>Заполнить месяц</b>\n\nДля какого кабинета?", kb(*rows))


async def b_backfill_choose_month(update, context, args):
    target = args[0]
    months = month_choices()
    rows = [[(month_label(m), f"bfm:{target}:{m}")] for m in months]
    back = ("⬅️ Назад", "bf") if target == "all" else ("⬅️ К кабинету", f"a:{target}")
    rows.append([back])
    await show(
        update,
        "За какой месяц заполнить пустые дни?\n"
        "<i>Уже заполненные дни не перезаписываются. Текущий месяц — по вчерашний день.</i>",
        kb(*rows),
    )


def _target_label(target: str) -> str:
    if target == "all":
        return "все кабинеты"
    accounts, idx = _account_or_none(target)
    return f"«{accounts[idx]['name']}»" if idx is not None else target


async def b_backfill_confirm(update, context, args):
    target, month = args[0], args[1]
    await show(
        update,
        f"Заполнить пустые дни за <b>{month_label(month)}</b> — {esc(_target_label(target))}?",
        kb([("▶️ Запустить", f"bfgo:{target}:{month}"), ("Отмена", f"bfa:{target}")]),
    )


async def b_backfill_go(update, context, args):
    target, month = args[0], args[1]
    cli_args = ["--backfill-month", "--month", month]
    if target != "all":
        cli_args += ["--account", target]
    await run_job(update, cli_args, f"Заполнение за {month_label(month)} — {_target_label(target)}")


async def b_refresh(update, context, args):
    await show(
        update,
        "🔄 Обновить последние дни для всех кабинетов?\n"
        "<i>То же, что делает ежедневный запуск по расписанию: перезаписывает последние 3 дня.</i>",
        kb([("▶️ Запустить", "rfgo"), ("Отмена", "m")]),
    )


async def b_refresh_go(update, context, args):
    await run_job(update, [], "Обновление последних дней")


BUTTONS = {
    "m": b_menu,
    "list": b_list,
    "a": b_account,
    "s": b_service,
    "help": b_help,
    "add": b_add,
    "atyp": b_account_type,
    "save": b_save,
    "cancel": b_cancel,
    "sadd": b_service_add,
    "styp": b_service_type,
    "sdel": b_service_delete,
    "sdelok": b_service_delete_ok,
    "schk": b_service_check,
    "e": b_edit,
    "se": b_service_edit,
    "del": b_delete,
    "delok": b_delete_ok,
    "chk": b_check,
    "bf": b_backfill_choose_account,
    "bfa": b_backfill_choose_month,
    "bfm": b_backfill_confirm,
    "bfgo": b_backfill_go,
    "rf": b_refresh,
    "rfgo": b_refresh_go,
}


# =============================== Текстовый ввод ===============================


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await is_allowed(update):
        return
    flow = context.user_data.get("flow")
    if not flow:
        await update.effective_chat.send_message(MAIN_MENU_TEXT, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)
        return

    text = (update.message.text or "").strip()
    handler = TEXT_STEPS.get(flow["step"])
    if handler is None:
        context.user_data.pop("flow", None)
        await update.effective_chat.send_message(MAIN_MENU_TEXT, reply_markup=main_menu_kb(), parse_mode=ParseMode.HTML)
        return
    try:
        await handler(update, context, flow, text)
    except ValueError as e:
        await update.effective_chat.send_message(f"⚠️ {esc(e)}\n\nПопробуйте ещё раз или /cancel", parse_mode=ParseMode.HTML)


async def reply(update: Update, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    await update.effective_chat.send_message(
        text, reply_markup=markup, parse_mode=ParseMode.HTML, link_preview_options=NO_PREVIEW
    )


async def t_add_name(update, context, flow, text):
    if not text:
        raise ValueError("Название не может быть пустым")
    flow["name"] = text[:100]
    flow["step"] = "add_id"
    await reply(
        update,
        "Шаг 2/3. Пришлите ID рекламного кабинета.\n"
        "Его видно в адресной строке Ads Manager: <code>act=1234567890</code>. "
        "Можно прислать число, <code>act_1234567890</code> или ссылку целиком.",
    )


async def t_add_id(update, context, flow, text):
    act = store.normalize_account_id(text)
    if store.find_account_index(store.load_accounts(), act) is not None:
        raise ValueError(f"Кабинет {act} уже есть в списке")
    flow["act"] = act
    await reply(update, "🩺 Проверяю доступ к кабинету в Meta…")
    _, meta_text = await check_meta(act)
    flow["step"] = "add_type"
    await reply(
        update,
        f"{meta_text}\n\n"
        "Все кампании кабинета пишутся в одну таблицу, или их нужно разделить по услугам "
        "(разные таблицы по ключевым словам в названии кампании)?",
        kb([("📄 Одна таблица", "atyp:one")], [("🧩 Несколько услуг", "atyp:svc")], [("Отмена", "cancel")]),
    )


async def t_add_sheet(update, context, flow, text):
    sheet = store.parse_spreadsheet_id(text)
    flow["sheet"] = sheet
    await reply(update, "🩺 Проверяю доступ к таблице…")
    _, sheet_text = await check_sheet(sheet)
    flow["step"] = "add_confirm"
    await reply(
        update,
        f"{sheet_text}\n\n<b>Сохранить кабинет?</b>\n"
        f"Название: {esc(flow['name'])}\nID: <code>{esc(flow['act'])}</code>\nТаблица: {_sheet_link(sheet)}\n\n"
        "<i>Если доступа к таблице пока нет — можно сохранить и выдать доступ позже.</i>",
        kb([("✅ Сохранить", "save"), ("Отмена", "cancel")]),
    )


async def t_svc_name(update, context, flow, text):
    if not text:
        raise ValueError("Название не может быть пустым")
    flow["name"] = text[:100]
    accounts, idx = _account_or_none(flow["act"])
    if idx is None:
        context.user_data.pop("flow", None)
        await reply(update, "Кабинет не найден.", back_to_menu_kb())
        return
    has_catch_all = any(s.get("is_catch_all") for s in accounts[idx].get("services", []))
    rows = [[("🔑 По ключевым словам", "styp:kw")]]
    if not has_catch_all:
        rows.append([("📦 Все остальные кампании", "styp:all")])
    rows.append([("Отмена", "cancel")])
    flow["step"] = "svc_type"
    await reply(update, "Какие кампании относятся к этой услуге?", kb(*rows))


async def t_svc_kw(update, context, flow, text):
    flow["keywords"] = store.parse_keywords(text)
    flow["step"] = "svc_sheet"
    await reply(update, "Пришлите ссылку на Google-таблицу для этой услуги (или её ID).")


async def t_svc_sheet(update, context, flow, text):
    sheet = store.parse_spreadsheet_id(text)
    accounts, idx = _account_or_none(flow["act"])
    if idx is None:
        context.user_data.pop("flow", None)
        await reply(update, "Кабинет не найден.", back_to_menu_kb())
        return
    service: dict[str, Any] = {"name": flow["name"], "spreadsheet_id": sheet}
    if flow.get("catch_all"):
        service["is_catch_all"] = True
    else:
        service["keywords"] = flow["keywords"]
    accounts[idx].setdefault("services", []).append(service)
    store.save_accounts(accounts)
    logger.info("Добавлена услуга %s в %s (user_id=%s)", flow["name"], flow["act"], update.effective_user.id)
    context.user_data.pop("flow", None)

    await reply(update, "🩺 Проверяю доступ к таблице…")
    _, sheet_text = await check_sheet(sheet)
    text_card, markup = account_card(accounts[idx])
    await reply(update, f"✅ Услуга «{esc(flow['name'])}» сохранена.\n{sheet_text}\n\n{text_card}", markup)


async def t_edit(update, context, flow, text):
    accounts, idx = _account_or_none(flow["act"])
    if idx is None:
        context.user_data.pop("flow", None)
        await reply(update, "Кабинет не найден.", back_to_menu_kb())
        return
    acc = accounts[idx]
    svc_index = flow.get("svc")
    if svc_index is not None:
        if svc_index >= len(acc.get("services", [])):
            context.user_data.pop("flow", None)
            await reply(update, "Услуга не найдена.", back_to_menu_kb())
            return
        target = acc["services"][svc_index]
    else:
        target = acc

    field = flow["field"]
    extra = ""
    if field == "name":
        if not text:
            raise ValueError("Название не может быть пустым")
        target["name"] = text[:100]
    elif field == "id":
        new_act = store.normalize_account_id(text)
        other = store.find_account_index(accounts, new_act)
        if other is not None and other != idx:
            raise ValueError(f"Кабинет {new_act} уже есть в списке")
        acc["fb_account_id"] = new_act
        _, extra = await check_meta(new_act)
    elif field == "sheet":
        target["spreadsheet_id"] = store.parse_spreadsheet_id(text)
        _, extra = await check_sheet(target["spreadsheet_id"])
    elif field == "kw":
        target["keywords"] = store.parse_keywords(text)
    elif field == "conv":
        if text in ("-", "—", ""):
            target.pop("custom_requests_action_type", None)
        elif not re.fullmatch(r"[A-Za-z0-9_.]+", text):
            raise ValueError("action_type состоит из латиницы, цифр, точек и подчёркиваний")
        else:
            target["custom_requests_action_type"] = text

    store.save_accounts(accounts)
    logger.info("Изменено поле %s у %s (user_id=%s)", field, flow["act"], update.effective_user.id)
    context.user_data.pop("flow", None)

    if svc_index is not None:
        card_text, markup = service_card(acc, svc_index)
    else:
        card_text, markup = account_card(acc)
    await reply(update, "✅ Сохранено." + (f"\n{extra}" if extra else "") + "\n\n" + card_text, markup)


TEXT_STEPS = {
    "add_name": t_add_name,
    "add_id": t_add_id,
    "add_sheet": t_add_sheet,
    "svc_name": t_svc_name,
    "svc_kw": t_svc_kw,
    "svc_sheet": t_svc_sheet,
    "edit": t_edit,
}


# =============================== Запуск ===============================


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Ошибка в обработчике", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await update.effective_chat.send_message(
                f"❌ Ошибка: {esc(str(context.error)[:500])}", parse_mode=ParseMode.HTML, reply_markup=back_to_menu_kb()
            )
        except Exception:  # noqa: BLE001
            pass


def build_application(token: str) -> Application:
    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    token = _setting("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("Не задан TELEGRAM_BOT_TOKEN (config.py или переменная окружения)")
    if not allowed_user_ids():
        logger.warning(
            "TELEGRAM_ALLOWED_USER_IDS пуст — бот никого не пустит. Напишите боту /id, "
            "добавьте свой ID в config.py и перезапустите."
        )
    logger.info("Файл кабинетов: %s", store.accounts_file_path())
    build_application(token).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
