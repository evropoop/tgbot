"""
Telegram-бот «Анкета» (проект tgbot).
- 5 шагов анкеты (19 вопросов + условный п. 13.1)
- Клинический скрининг с красным флагом противопоказаний
- Тегирование домашнего ухода (п. 13 -> Голосовое №1, №2, №3)
- Финальная воронка: голосовое с вопросом -> ответ -> кнопка [ ОТПРАВИТЬ АНКЕТУ ]
- Техническая страховка для длинных анкет и клиентов без @username
- Экспорт анкет в CSV (/export) и пересылка в топики/ЛС специалиста
"""

import os
import re
import csv
import html
import json
import asyncio
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Optional, List, Dict, Any, Set

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove,
    ReplyKeyboardMarkup, KeyboardButton, FSInputFile, BufferedInputFile
)
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest

import database as db
from prodamus_hmac import HmacHelper, flatten_form, parse_bracket_form


# ================== ЗАГРУЗКА .ENV (ЕСЛИ ЕСТЬ) ==================
def _load_env_file():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.isfile(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k not in os.environ:
                        os.environ[k] = v


_load_env_file()

# ================== НАСТРОЙКА ЛОГОВ И АНАЛИТИКИ ВОРОНКИ ==================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

FUNNEL_STEP_LABELS: Dict[str, str] = {
    "start": "Вход /start",
    "greeting": "Показано приветствие",
    "survey_start": "Нажата кнопка «Начать»",
    "show_q1": "Вопрос 1 (Что беспокоит)",
    "show_q2": "Вопрос 2 (Тип кожи)",
    "show_q3": "Вопрос 3 (Солнце)",
    "show_q4": "Вопрос 4 (В течение дня)",
    "show_q5": "Вопрос 5 (Острые состояния)",
    "show_q6": "Вопрос 6 (Лицо утром)",
    "show_q7": "Вопрос 7 (Привычки)",
    "show_q8": "Вопрос 8 (Противопоказания)",
    "show_q9": "Вопрос 9 (Хронические)",
    "show_q10": "Вопрос 10 (Препараты/БАДы)",
    "show_q10_detail": "Вопрос 10.1 (Уточнение БАДы)",
    "show_q11": "Вопрос 11 (Аллергии)",
    "show_q11_detail": "Вопрос 11.1 (Уточнение аллергии)",
    "show_q12": "Вопрос 12 (Процедуры)",
    "show_q13": "Вопрос 13 (Домашний уход)",
    "show_q13_1": "Вопрос 13.1 (Средства на полке)",
    "show_q14": "Вопрос 14 (Опыт с активами)",
    "show_q15": "Вопрос 15 (Бюджет)",
    "show_q16": "Вопрос 16 (Имя)",
    "show_q17": "Вопрос 17 (Возраст)",
    "show_q18": "Вопрос 18 (Город)",
    "show_q19": "Вопрос 19 (Контакт)",
    "survey_done": "Анкета 1–19 завершена",
    "voice_sent": "Отправлено голосовое",
    "voice_error": "Ошибка отправки голосового",
    "voice_reply": "Ответ на голосовое",
    "pay_screen": "Показан экран брони (500 ₽)",
    "pay_yes": "Оплата подтверждена (Prodamus)",
    "pay_details": "Нажато «Уточнить детали»",
    "pay_question": "Нажато «Есть вопрос перед оплатой»",
    "pay_no": "Отказ от оплаты",
    "pay_reconsider": "Возврат к оплате",
    "pm_button_sent": "Выдана кнопка перехода в диалог",
    "specialist_forwarded": "Анкета отправлена в админ-чат",
    "push_abandoned": "Отправлен пуш: брошенная анкета",
    "push_unpaid_1": "Отправлен пуш: неоплата №1",
    "push_unpaid_2": "Отправлен пуш: неоплата №2",
    "push_admin_24h": "Отправлен админ-алерт: 24 ч без оплаты",
    "survey_resumed": "Нажата кнопка «Продолжить анкету»",
    "back": "Возврат «Назад»",
    "validation_fail": "Ошибка ввода на шаге",
    "pay_text_instead_of_btn": "Текст вместо кнопки брони 500 ₽",
    "private_msg": "Сообщение в ЛС боту",
}


def log_funnel(
    user_id: int,
    username: Optional[str],
    step_key: str,
    detail: str = "",
    save_db: bool = True,
):
    """Пишет подписанный лог воронки в консоль и фиксирует шаг в БД для /stats."""
    label = FUNNEL_STEP_LABELS.get(step_key, step_key)
    u_tag = f"@{username}" if username else f"id:{user_id}"
    clean_detail = (detail or "").replace("\n", " ").strip()
    detail_part = f" | {clean_detail[:200]}" if clean_detail else ""
    logger.info(f"[ВОРОНКА] [{step_key}] {label} | user={user_id} ({u_tag}){detail_part}")
    if save_db and user_id:
        try:
            db.log_funnel_step(user_id, username, step_key, label, clean_detail[:300])
        except Exception as e:
            logger.debug(f"Не удалось записать шаг воронки в БД: {e}")


def log_funnel_from_message(
    message: types.Message,
    step_key: str,
    detail: str = "",
    user: Optional[types.User] = None,
    save_db: bool = True,
):
    """Безопасно извлекает user_id и username клиента даже при вызове из callback.message."""
    if user is not None:
        uid = user.id
        uname = user.username
    elif message.chat and message.chat.type == "private":
        uid = message.chat.id
        uname = message.chat.username
    elif message.from_user:
        uid = message.from_user.id
        uname = message.from_user.username
    else:
        uid = 0
        uname = None
    log_funnel(uid, uname, step_key, detail=detail, save_db=save_db)

# ================== КОНФИГУРАЦИЯ ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    logger.warning("⚠️ BOT_TOKEN не найден в переменных окружения. Укажите BOT_TOKEN для запуска бота.")
    BOT_TOKEN = "0000000000:AAPlaceholderTokenForTestingOnly0000"

_owner_env = os.getenv("OWNER_IDS")
if _owner_env:
    try:
        OWNER_IDS = [int(x.strip()) for x in _owner_env.split(",") if x.strip().lstrip("-").isdigit()]
    except Exception:
        OWNER_IDS = [1745568601, 7875791813]
else:
    OWNER_IDS = [1745568601, 7875791813]

IMAGE_URL = "https://pbt.storage.yandexcloud.net/cp_upload/3226d6315635f4e60bebd98a6421ea7a_full.jpeg"
OPERATOR_PERSONAL_USERNAME = os.getenv("OPERATOR_PERSONAL_USERNAME", "miroslavskayaboks").strip().lstrip("@")
MANUAL_PAY_ADMIN_ID = 1962088357
MANUAL_PAY_ADMIN_USERNAME = "evro_poop"
OFFER_URL = os.getenv("OFFER_URL", "https://docs.google.com/document/d/1FOaPp-S5rpJSlg2qWukQ3cyBCjxhEbfd0LCLaM4gE08/edit?usp=sharing").strip()
CONSENT_URL = os.getenv("CONSENT_URL", "https://docs.google.com/document/d/1OzOPwWki-_hdjY30R0A9Wp3xsdBGvrlnNPRT-IhgynA/edit?usp=sharing").strip()

PRODAMUS_URL = (os.getenv("PRODAMUS_URL") or "").strip()
PRODAMUS_SECRET = (os.getenv("PRODAMUS_SECRET") or "").strip()
PRODAMUS_SYS = (os.getenv("PRODAMUS_SYS") or "").strip()

BOOKING_AMOUNT = 500
BOOKING_PRODUCT_NAME = "Предоплата информационно-консультационной услуги: онлайн-разбор домашнего ухода"

MSK_TZ = timezone(timedelta(hours=3))
ABANDONED_DELAY_HOURS = 2.5
UNPAID_1_DELAY_HOURS = 2.5
UNPAID_2_DELAY_HOURS = 22.0
ADMIN_24H_DELAY_HOURS = 24.0

_CACHED_BOT_USERNAME: Optional[str] = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.join(BASE_DIR, "voice_messages")

# Поддерживаемые пути для голосовых №1, №2 и №3
VOICE_CANDIDATES = {
    "voice_1": [
        os.path.join(VOICE_DIR, "voice_1.ogg"),
        os.path.join(VOICE_DIR, "voice_1.mp3"),
        os.path.join(VOICE_DIR, "voice_full_shelf.ogg"),
        os.path.join(VOICE_DIR, "voice_full_shelf.mp3"),
    ],
    "voice_2": [
        os.path.join(VOICE_DIR, "voice_2.ogg"),
        os.path.join(VOICE_DIR, "voice_2.mp3"),
        os.path.join(VOICE_DIR, "voice_has_base.ogg"),
        os.path.join(VOICE_DIR, "voice_has_base.mp3"),
    ],
    "voice_3": [
        os.path.join(VOICE_DIR, "voice_3.ogg"),
        os.path.join(VOICE_DIR, "voice_3.mp3"),
        os.path.join(VOICE_DIR, "voice_no_care.ogg"),
        os.path.join(VOICE_DIR, "voice_no_care.mp3"),
    ],
}

# Красный флаг при выборе любого пункта в п. 8, кроме последнего
CONTRAINDICATION_RED_FLAG = "⚠️ ВНИМАНИЕ: У КЛИЕНТА ЕСТЬ ПРОТИВОПОКАЗАНИЯ!"

# Безопасный лимит длины ссылки для кнопки t.me/...?text=... (лимит Telegram Bot API — 2048 символов)
MAX_TELEGRAM_URL_LEN = 2000

IGNORED_MEDIA_GROUPS: Set[str] = set()


def get_voice_path_for_tag(voice_tag: str) -> Optional[str]:
    """Возвращает существующий путь к голосовому файлу для тега voice_1 / voice_2 / voice_3."""
    candidates = VOICE_CANDIDATES.get(voice_tag, VOICE_CANDIDATES["voice_3"])
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0] if candidates else None


def get_operator_chat_id() -> Optional[int]:
    db_val = db.get_setting("operator_chat_id")
    if db_val:
        try:
            return int(db_val)
        except ValueError:
            pass
    env_val = os.getenv("OPERATOR_CHAT_ID") or os.getenv("FORUM_CHAT_ID") or os.getenv("GROUP_ID")
    if env_val:
        try:
            return int(env_val)
        except ValueError:
            pass
    return None


# ================== ИНИЦИАЛИЗАЦИЯ ==================
storage = MemoryStorage()
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=storage)


# ================== FSM СОСТОЯНИЯ ==================
class Form(StatesGroup):
    waiting_for_start = State()
    survey_step = State()
    waiting_for_text = State()
    waiting_for_voice_reply = State()
    waiting_for_payment_ready = State()


# ================== БРОНЬ 500 ₽ (PRODAMUS + АВТОНАПОМИНАНИЯ) ==================
BOOKING_SCREEN_TEXT = (
    "Стартовый разбор домашнего ухода — 1 500 ₽\n"
    "Практикующий косметолог-эстетист · по фото и анкете\n\n"
    "Что входит:\n"
    "• оценка состояния кожи по фото при дневном свете с учётом анкеты;\n"
    "• проверка текущих средств (если они есть): что оставить, что поставить на паузу и что конфликтует — без критики за прошлые покупки;\n"
    "• протокол ухода под ваши задачи — на основе текущего ухода или с нуля.\n\n"
    "По цене это как одно средство, купленное наугад. И это не «продающая» сессия: с готовым планом вы выйдете в любом случае. "
    "Если после оценки увижу, что могу помочь дальше с подбором средств, — предложу, но разбор работает и сам по себе.\n\n"
    "Бронь места — 500 ₽ (входит в стоимость). Оставшиеся 1 000 ₽ оплатите после того, как назначим дату разбора и вы пришлёте фото.\n\n"
    "Подтверждение и кнопка для перехода в диалог со мной придут сюда автоматически (обычно за пару минут). "
    "Если карта не из РФ или не открывается оплата — нажмите «Есть вопрос перед оплатой»."
)

PUSH_ABANDONED_TEXT = (
    "Вы начали заполнять анкету, но немного не успели закончить 🙂 "
    "Ваши ответы сохранились — чтобы я смогла посмотреть вашу кожу и задачу, "
    "осталось буквально пару вопросов. Продолжим?"
)

PUSH_UNPAID_1_TEXT = (
    "Вы заполнили анкету, но место на Стартовый разбор пока не закрепили. "
    "Если отвлеклись или что-то зависло с оплатой — ссылка на бронь (500 ₽) ниже, "
    "она входит в общую стоимость разбора (1 500 ₽). А если появился вопрос — просто нажмите кнопку, я отвечу лично."
)

PUSH_UNPAID_2_TEXT = (
    "Оставляю последнее напоминание по вашей анкете — дальше беспокоить не буду 🙂 "
    "Если вас что-то смущает перед разбором (например, подойдёт ли он именно под вашу кожу, "
    "как всё проходит или какие будут шаги дальше) — напишите, я спокойно отвечу в личные сообщения. "
    "Ссылка на бронь 500 ₽ и анкета сохранятся в этом чате, вернуться можно в любой момент."
)

QUESTION_REPLY_TEXT = (
    "Хорошо! Нажмите кнопку ниже, чтобы открыть диалог и отправить ваш вопрос "
    "вместе с номером заявки — отвечу лично (обычно в течение дня):"
)


def now_msk() -> datetime:
    return datetime.now(MSK_TZ)


def clamp_to_quiet_hours_msk(dt: datetime) -> datetime:
    """Переносит время пуша в разрешённое окно 11:00–20:00 МСК."""
    dt_msk = dt.astimezone(MSK_TZ) if dt.tzinfo else dt.replace(tzinfo=MSK_TZ)
    if dt_msk.hour < 11:
        return dt_msk.replace(hour=11, minute=0, second=0, microsecond=0)
    if dt_msk.hour >= 20:
        next_day = dt_msk + timedelta(days=1)
        return next_day.replace(hour=11, minute=0, second=0, microsecond=0)
    return dt_msk.replace(microsecond=0)


async def get_bot_username() -> str:
    global _CACHED_BOT_USERNAME
    if _CACHED_BOT_USERNAME:
        return _CACHED_BOT_USERNAME
    try:
        me = await bot.get_me()
        if me and me.username:
            _CACHED_BOT_USERNAME = me.username
            return _CACHED_BOT_USERNAME
    except Exception as e:
        logger.warning(f"Не удалось получить username бота: {e}")
    return os.getenv("BOT_USERNAME", "MariaCosmetologistBot").strip().lstrip("@")


async def generate_prodamus_booking_link(app_id: int, user_id: int) -> Optional[str]:
    """Генерирует подписанную платёжную ссылку Prodamus на бронь 500 ₽ (как в cosmetic_bot)."""
    if not PRODAMUS_URL or not PRODAMUS_SECRET or not PRODAMUS_SYS:
        logger.error("❌ Prodamus не настроен (PRODAMUS_URL / PRODAMUS_SECRET / PRODAMUS_SYS пустые).")
        return None

    order_id = f"anketa-{app_id}-{user_id}-{int(now_msk().timestamp())}"
    bot_username = await get_bot_username()
    success_url = f"https://t.me/{bot_username}?start=pay_wait_{app_id}"
    return_url = f"https://t.me/{bot_username}"

    data = {
        "do": "pay",
        "sys": PRODAMUS_SYS,
        "order_id": order_id,
        "customer_extra": f"Заявка №{app_id} (TG ID: {user_id})",
        "urlSuccess": success_url,
        "urlReturn": return_url,
        "products": [
            {
                "name": BOOKING_PRODUCT_NAME,
                "price": str(BOOKING_AMOUNT),
                "quantity": "1",
            }
        ],
    }

    signature_url = (os.getenv("PRODAMUS_NOTIFICATION_URL") or "").strip()
    if signature_url:
        data["urlNotification"] = signature_url

    signature = HmacHelper.create(data, PRODAMUS_SECRET)
    data["signature"] = signature
    flat_params = flatten_form(data)
    url = f"{PRODAMUS_URL}?{urllib.parse.urlencode(flat_params)}"
    logger.info(f"💳 Prodamus booking link generated: order_id={order_id!r}, app_id={app_id}, user={user_id}")
    return url


async def build_booking_keyboard(
    app_id: int,
    user_id: int,
    question_first: bool = False,
    result_text: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Строит клавиатуру ровно из 2 URL-кнопок (оплата брони 500 ₽ + прямой переход в ЛС с вопросом)."""
    if result_text is None:
        app_row = db.get_application(app_id) if app_id else None
        user_row = db.get_user(user_id) or {}
        result_text = (app_row.get("voice_reply") if app_row else None) or user_row.get("voice_reply") or ""

    pay_url = await generate_prodamus_booking_link(app_id, user_id)
    pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "есть вопрос перед оплатой", result_text)
    question_btn = InlineKeyboardButton(
        text="💬 Есть вопрос перед оплатой",
        url=pm_url,
    )
    if pay_url:
        pay_btn = InlineKeyboardButton(text="💳 Внести бронь — 500 ₽", url=pay_url)
        rows = [[question_btn], [pay_btn]] if question_first else [[pay_btn], [question_btn]]
    else:
        rows = [[question_btn]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ================== КОНФИГУРАЦИЯ ВСЕХ 19 ВОПРОСОВ АНКЕТЫ ==================
SURVEY_STEPS: Dict[str, Dict[str, Any]] = {
    # --- ШАГ 1: Первичный сбор анамнеза ---
    "q1": {
        "step_header": "ШАГ 1: Первичный сбор анамнеза",
        "text": "1. Что беспокоит в первую очередь? (можно выбрать несколько)",
        "type": "multi",
        "options": [
            ("Морщины и потеря тонуса", "age"),
            ("Птоз (потеря овала)", "ptosis"),
            ("Отёчность, пастозность", "edema"),
            ("Купероз и краснота", "couperose"),
            ("Закрытые комедоны / бугорки", "comedones"),
            ("Чёрные точки / расширенные поры", "pores"),
            ("Воспаления / акне", "acne"),
            ("Пигментация / неровный тон", "pigment"),
            ("Сухость / шелушение", "dry"),
            ("Тусклый цвет лица", "dull"),
        ],
    },
    "q2": {
        "step_header": "ШАГ 1: Первичный сбор анамнеза",
        "text": "2. Как бы вы оценили свой тип кожи?",
        "type": "single",
        "options": [
            ("Сухая", "skin_dry"),
            ("Нормальная", "skin_normal"),
            ("Комбинированная", "skin_combo"),
            ("Жирная", "skin_oily"),
            ("Затрудняюсь определить", "skin_unknown"),
        ],
    },
    "q3": {
        "step_header": "ШАГ 1: Первичный сбор анамнеза",
        "text": "3. Как ваша кожа реагирует на солнце?",
        "type": "single",
        "options": [
            ("Быстро обгораю, почти не загораю", "sun_burn_fast"),
            ("Иногда обгораю, затем загораю", "sun_sometimes"),
            ("Загораю легко, почти не обгораю", "sun_tan_easy"),
        ],
    },
    "q4": {
        "step_header": "ШАГ 1: Первичный сбор анамнеза",
        "text": "4. Что из перечисленного бывает с кожей в течение дня? (можно выбрать несколько)",
        "type": "multi",
        "exclusive_idx": 5,
        "options": [
            ("Стянутость после умывания", "tightness"),
            ("Густой жирный блеск", "seboprofit"),
            ("Кожа истончённая, «пергаментная»", "barrier_broken"),
            ("Жжение или реакция на воду/крем", "reactive"),
            ("Шелушения", "peeling"),
            ("Всё комфортно", "day_comfort"),
        ],
    },
    "q5": {
        "step_header": "ШАГ 1: Первичный сбор анамнеза",
        "text": "5. Есть ли сейчас острые состояния? (можно выбрать несколько)",
        "type": "multi",
        "exclusive_idx": 3,
        "options": [
            ("Свежий солнечный ожог", "acute_sunburn"),
            ("Обострение дерматита / экземы", "acute_dermatitis"),
            ("Сильное раздражение от активов", "acute_irritation"),
            ("Ничего из перечисленного", "acute_none"),
        ],
    },

    # --- ШАГ 2: Привычки и утреннее состояние ---
    "q6": {
        "step_header": "ШАГ 2: Привычки и утреннее состояние",
        "text": "6. Как чаще всего выглядит лицо утром?",
        "type": "single",
        "options": [
            ("Отёчное, «помятое»", "morning_edema"),
            ("С заломами от подушки", "morning_creases"),
            ("Свежее, без отёков", "morning_fresh"),
        ],
    },
    "q7": {
        "step_header": "ШАГ 2: Привычки и утреннее состояние",
        "text": "7. Какие привычки замечаете за собой? (можно выбрать несколько)",
        "type": "multi",
        "exclusive_idx": 4,
        "options": [
            ("Сжимаю челюсти", "habit_jaw"),
            ("Щурюсь", "habit_squint"),
            ("Подпираю лицо рукой", "habit_hand"),
            ("Сплю лицом в подушку", "habit_pillow"),
            ("Ничего из перечисленного", "habit_none"),
        ],
    },

    # --- ШАГ 3: Клинический скрининг (безопасность) ---
    "q8": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "8. Есть ли у вас следующие состояния или противопоказания? (можно выбрать несколько)",
        "type": "multi",
        "exclusive_idx": 4,
        "options": [
            ("Онкология", "contra_oncology"),
            ("Приём системных ретиноидов (изотретиноин)", "contra_isotretinoin"),
            ("Беременность / грудное вскармливание", "pregnancy"),
            ("Аутоиммунные заболевания в обострении", "contra_autoimmune"),
            ("Нет ни одного из вышеперечисленного", "contra_none"),
        ],
    },
    "q9": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "9. Есть ли хронические особенности, о которых важно знать? (можно выбрать несколько)",
        "type": "multi",
        "exclusive_idx": 3,
        "options": [
            ("ЖКТ", "chronic_git"),
            ("Щитовидная железа", "chronic_thyroid"),
            ("Гормональные особенности", "chronic_hormones"),
            ("Нет / не знаю", "chronic_none"),
        ],
    },
    "q10": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "10. Принимаете ли вы сейчас препараты или БАДы?",
        "type": "single",
        "options": [
            ("Принимаю БАДы / витамины", "meds_supplements"),
            ("Принимаю лекарства (напишу ниже)", "meds_drugs"),
            ("Ничего не принимаю", "meds_none"),
        ],
    },
    "q10_detail": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "Уточните, какие именно препараты или БАДы вы принимаете:",
        "type": "text",
        "optional": True,
    },
    "q11": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "11. Есть ли у вас аллергии?",
        "type": "single",
        "options": [
            ("Нет, аллергии нет", "allergy_none"),
            ("Пищевая аллергия", "allergy_food"),
            ("Аллергия на косметику или компоненты", "allergy_cosmetic"),
        ],
    },
    "q11_detail": {
        "step_header": "ШАГ 3: Клинический скрининг (безопасность)",
        "text": "Уточните, на что именно у вас аллергия (название продукта или компонента):",
        "type": "text",
        "optional": True,
    },

    # --- ШАГ 4: Аудит текущего ухода и бюджет ---
    "q12": {
        "step_header": "ШАГ 4: Аудит текущего ухода и бюджет",
        "text": "12. Делали ли вы процедуры у косметолога за последние 3 месяца?",
        "type": "multi",
        "exclusive_idx": 0,
        "options": [
            ("Не проходила", "proc_none"),
            ("Чистка / пилинг", "proc_peeling"),
            ("Инъекции / ботокс", "proc_injections"),
            ("Аппаратные процедуры", "proc_hardware"),
        ],
    },
    "q13": {
        "step_header": "ШАГ 4: Аудит текущего ухода и бюджет",
        "text": "13. Как сейчас выглядит ваш домашний уход?",
        "type": "single",
        "options": [
            ("Много разных средств / полная полка", "voice_1"),
            ("Есть базовый минимум (1–3 средства)", "voice_2"),
            ("Ухода сейчас практически нет", "voice_3"),
        ],
    },
    "q13_1": {
        "step_header": "ШАГ 4: Аудит текущего ухода и бюджет",
        "text": (
            "13.1. Напишите, чем именно вы сейчас пользуетесь дома "
            "(очищение, тоник, сыворотки, крем, SPF). Можно перечислить названиями "
            "или просто написать, что стоит на полке."
        ),
        "type": "text",
    },
    "q14": {
        "step_header": "ШАГ 4: Аудит текущего ухода и бюджет",
        "text": "14. Был ли опыт с активами (ретинол, кислоты, витамин С, азелаиновая кислота)? Как реагировала кожа?",
        "type": "text",
    },
    "q15": {
        "step_header": "ШАГ 4: Аудит текущего ухода и бюджет",
        "text": "15. Какой бюджет вам комфортно заложить на обновление ухода или сборку индивидуального бокса на 3–4 месяца?",
        "type": "single",
        "options": [
            ("До 7 000 ₽ (базовый минимум)", "budget_low"),
            ("7 000 – 15 000 ₽ (оптимальный уход)", "budget_mid"),
            ("От 15 000 ₽ (полный системный бокс)", "budget_high"),
            ("Нужна схема ухода (буду покупать сама)", "budget_scheme"),
        ],
    },

    # --- ШАГ 5: Контакты ---
    "q16": {
        "step_header": "ШАГ 5: Контакты",
        "text": "16. Как к вам обращаться? (Имя)",
        "type": "text",
    },
    "q17": {
        "step_header": "ШАГ 5: Контакты",
        "text": "17. Сколько вам полных лет?",
        "type": "text",
    },
    "q18": {
        "step_header": "ШАГ 5: Контакты",
        "text": "18. Город проживания",
        "type": "text",
    },
    "q19": {
        "step_header": "ШАГ 5: Контакты",
        "text": "19. Удобный контакт для связи (номер телефона для WhatsApp / Telegram или ваш @username)",
        "type": "contact",
    },
}


# ================== ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ==================
def split_message_text(text: str, max_len: int = 4000) -> List[str]:
    if len(text) <= max_len:
        return [text]
    parts = []
    while len(text) > max_len:
        split_idx = text.rfind("\n\n", 0, max_len)
        if split_idx == -1:
            split_idx = text.rfind("\n", 0, max_len)
        if split_idx == -1:
            split_idx = max_len
        parts.append(text[:split_idx].strip())
        text = text[split_idx:].strip()
    if text:
        parts.append(text)
    return parts


def collect_all_tags(selected_indices: Dict[str, List[int]]) -> List[str]:
    """Собирает единый список тегов из всех выбранных вариантов по всем вопросам."""
    tags: List[str] = []
    for q_id, idxs in selected_indices.items():
        q_cfg = SURVEY_STEPS.get(q_id)
        if not q_cfg or "options" not in q_cfg:
            continue
        for idx in idxs:
            if 0 <= idx < len(q_cfg["options"]):
                tag = q_cfg["options"][idx][1]
                if tag and tag not in tags:
                    tags.append(tag)
    return tags


def evaluate_contraindications(selected_indices: Dict[str, List[int]]) -> tuple[bool, str, str]:
    """
    Проверяет п. 8 (противопоказания).
    При выборе любого пункта, кроме последнего (индекс 4 — «Нет ни одного из вышеперечисленного»),
    возвращает (True, CONTRAINDICATION_RED_FLAG, список выбранных противопоказаний).
    """
    q8_idxs = selected_indices.get("q8", [])
    q8_opts = SURVEY_STEPS["q8"]["options"]
    exclusive_idx = SURVEY_STEPS["q8"]["exclusive_idx"]  # 4

    flagged_items = [
        q8_opts[i][0]
        for i in q8_idxs
        if 0 <= i < len(q8_opts) and i != exclusive_idx
    ]
    if flagged_items:
        return True, CONTRAINDICATION_RED_FLAG, ", ".join(flagged_items)
    return False, "", ""


def generate_skin_analysis(user_name: str, tags: List[str], contra_list: str = "") -> str:
    """Генерирует сводный технический разбор по анамнезу для специалиста."""
    parts = [f"📊 Сводный разбор анамнеза — {user_name}\n"]

    # Красные флаги (п. 8)
    if contra_list:
        parts.append(f"{CONTRAINDICATION_RED_FLAG}\nОтмечено: {contra_list}.")

    if "contra_isotretinoin" in tags:
        parts.append(
            "💊 Системные ретиноиды: строгий запрет на кислоты, топические ретиноиды, пилинги и скрабы. "
            "Только бережное очищение, восстановление липидного барьера и SPF."
        )
    if "pregnancy" in tags:
        parts.append(
            "🤰 Беременность / ГВ: исключаем ретиноиды, высокие концентрации салициловой кислоты "
            "и потенциально тератогенные компоненты."
        )
    if any(t in tags for t in ["acute_sunburn", "acute_dermatitis", "acute_irritation"]):
        parts.append(
            "🆘 Острое состояние кожи: первым этапом требуется SOS-протокол восстановления барьера "
            "и снятия воспаления до введения любых активов."
        )

    # Базис кожи
    if "skin_dry" in tags and "seboprofit" in tags:
        parts.append(
            "💧 Компенсаторная жирность на фоне дефицита липидов: восстанавливаем гидролипидную мантию "
            "физиологичными эмолентами без жестких ПАВов."
        )
    elif any(t in tags for t in ["skin_dry", "barrier_broken", "dry", "peeling", "tightness"]):
        parts.append(
            "💧 Дефицит липидов и уязвимость барьера: приоритет на восстановление рогового слоя, "
            "снижение ТЭПВ и мягкое очищение."
        )
    elif any(t in tags for t in ["skin_oily", "skin_combo", "acne", "comedones", "seboprofit", "pores"]):
        parts.append(
            "🌿 Себорегуляция и работа с гиперкератозом: налаживаем отток себума и профилактику "
            "воспалений без пересушивания барьера."
        )
    else:
        parts.append(
            "⚖️ Поддержание физиологичного баланса кожи, защита от УФ и профилактика оксидативного стресса."
        )

    # Сосуды и чувствительность
    if any(t in tags for t in ["couperose", "reactive"]):
        parts.append(
            "🩸 Сосудистый компонент / реактивность: исключаем агрессивные триггеры, фокус на "
            "успокаивающие и капилляропротекторные активы."
        )

    # Отёчность и деформационный компонент
    if any(t in tags for t in ["edema", "ptosis", "morning_edema"]):
        parts.append(
            "🧊 Пастозность / деформационный компонент: подключаем лимфодренажные техники "
            "и коррекцию утренних/бытовых привычек."
        )

    # Возрастные и тоновые задачи
    if any(t in tags for t in ["age", "pigment", "dull"]):
        parts.append(
            "🎯 Целевые задачи по тону и тонусу: поэтапное внедрение антиоксидантов и стимулирующих "
            "активов после оценки переносимости."
        )

    return "\n\n".join(parts)


def build_readable_survey_blocks(
    app_id: int,
    user_id: int,
    username: Optional[str],
    answers: Dict[str, Any],
    has_contra: bool,
    contra_flag: str,
    contra_list: str,
    voice_reply: Optional[str] = None,
    payment_status: Optional[str] = None,
) -> str:
    """Формирует единый структурированный текст полной анкеты со всеми 19 вопросами."""
    lines: List[str] = []

    if has_contra and contra_flag:
        lines.append(f"🚨 {contra_flag}")
        if contra_list:
            lines.append(f"Противопоказания: {contra_list}")
        lines.append("")

    tg_handle = f"@{username}" if username else "нет @username"
    lines.append(f"Заявка №{app_id} | ID: {user_id} ({tg_handle})")
    if payment_status:
        lines.append(f"💳 Стартовый разбор (1 500 ₽): {payment_status}")
    lines.append("")

    # ШАГ 1
    lines.append("ШАГ 1: Первичный сбор анамнеза")
    lines.append(f"1. Беспокоит: {answers.get('q1', '—')}")
    lines.append(f"2. Тип кожи: {answers.get('q2', '—')}")
    lines.append(f"3. Реакция на солнце: {answers.get('q3', '—')}")
    lines.append(f"4. В течение дня: {answers.get('q4', '—')}")
    lines.append(f"5. Острые состояния: {answers.get('q5', '—')}")
    lines.append("")

    # ШАГ 2
    lines.append("ШАГ 2: Привычки и утреннее состояние")
    lines.append(f"6. Лицо утром: {answers.get('q6', '—')}")
    lines.append(f"7. Привычки: {answers.get('q7', '—')}")
    lines.append("")

    # ШАГ 3
    lines.append("ШАГ 3: Клинический скрининг (безопасность)")
    lines.append(f"8. Противопоказания: {answers.get('q8', '—')}")
    lines.append(f"9. Хронические особенности: {answers.get('q9', '—')}")
    lines.append(f"10. Препараты / БАДы: {answers.get('q10', '—')}")
    lines.append(f"11. Аллергии: {answers.get('q11', '—')}")
    lines.append("")

    # ШАГ 4
    lines.append("ШАГ 4: Аудит текущего ухода и бюджет")
    lines.append(f"12. Процедуры за 3 мес.: {answers.get('q12', '—')}")
    lines.append(f"13. Домашний уход: {answers.get('q13', '—')}")
    if answers.get("q13_1"):
        lines.append(f"13.1. Средства на полке: {answers.get('q13_1')}")
    lines.append(f"14. Опыт с активами: {answers.get('q14', '—')}")
    lines.append(f"15. Бюджет на 3–4 мес.: {answers.get('q15', '—')}")
    lines.append("")

    # ШАГ 5
    lines.append("ШАГ 5: Контакты")
    lines.append(f"16. Имя: {answers.get('q16', '—')}")
    lines.append(f"17. Возраст: {answers.get('q17', '—')}")
    lines.append(f"18. Город: {answers.get('q18', '—')}")
    lines.append(f"19. Контакт для связи: {answers.get('q19', '—')}")

    if voice_reply:
        lines.append("")
        lines.append(f"🎯 Главный результат в зеркале: {voice_reply}")

    return "\n".join(lines)


def build_status_pm_url(
    operator_username: str,
    app_id: int,
    status_phrase: str,
    result_text: str,
) -> str:
    """
    Формирует ссылку t.me/<operator>?text=... по шаблонам ТЗ с безопасным URL-кодированием
    и обрезкой {result_text} при превышении лимита длины URL в Telegram.
    """
    clean_op = (operator_username or "miroslavskayaboks").strip().lstrip("@")
    base_url = f"https://t.me/{clean_op}?text="
    clean_reply = re.sub(r"\s+", " ", (result_text or "")).strip()
    prefix = f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id} — {status_phrase}). Хочу такой результат: "

    if not clean_reply:
        return base_url + urllib.parse.quote(f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id} — {status_phrase}).")

    full_url = base_url + urllib.parse.quote(prefix + clean_reply)
    if len(full_url) <= MAX_TELEGRAM_URL_LEN:
        return full_url

    max_chars = len(clean_reply)
    while max_chars >= 20:
        max_chars = min(max_chars - 25, 380) if max_chars > 380 else max_chars - 25
        if max_chars < 20:
            break
        trimmed = clean_reply[:max_chars].rstrip() + "..."
        candidate = base_url + urllib.parse.quote(prefix + trimmed)
        if len(candidate) <= MAX_TELEGRAM_URL_LEN:
            return candidate

    return base_url + urllib.parse.quote(f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id} — {status_phrase}).")


def build_final_button_url(
    operator_username: str,
    app_id: int,
    full_survey_text: str,
    voice_reply: str,
    payment_status: Optional[str] = None,
) -> tuple[str, bool]:
    """
    Формирует ссылку t.me/<operator>?text=... для кнопки [ ОТПРАВИТЬ АНКЕТУ ].
    Возвращает кортеж (url, used_fallback):
    - Если полная анкета помещается в MAX_TELEGRAM_URL_LEN — возвращает полную анкету и used_fallback=False.
    - Если полная анкета превышает лимит символов — подставляет короткое сообщение с Заявка №...
      и текстом последнего ответа, возвращая used_fallback=True (срабатывает техническая страховка).
    """
    clean_op = (operator_username or "miroslavskayaboks").strip().lstrip("@")
    base_url = f"https://t.me/{clean_op}?text="

    full_url = base_url + urllib.parse.quote(full_survey_text)
    if len(full_url) <= MAX_TELEGRAM_URL_LEN:
        return full_url, False

    clean_reply = (voice_reply or "").strip()
    status_note = f" — {payment_status}" if payment_status else ""
    short_prefix = f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id}{status_note}). Хочу такой результат: "
    short_text = short_prefix + clean_reply
    short_url = base_url + urllib.parse.quote(short_text)

    # На случай если сам текст последнего ответа слишком длинный для URL-кнопки Telegram
    if len(short_url) > MAX_TELEGRAM_URL_LEN:
        max_reply_chars = 350
        while max_reply_chars >= 20:
            trimmed = clean_reply[:max_reply_chars].rstrip() + "..."
            candidate_url = base_url + urllib.parse.quote(short_prefix + trimmed)
            if len(candidate_url) <= MAX_TELEGRAM_URL_LEN:
                return candidate_url, True
            max_reply_chars -= 30
        return base_url + urllib.parse.quote(f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id}{status_note})."), True

    return short_url, True


def get_target_operators() -> Set[int]:
    ops = set(OWNER_IDS)
    ops.add(7875791813)
    return ops


def is_operator(user_id: int) -> bool:
    return user_id in get_target_operators()


def is_manual_pay_admin(tg_user: Optional[types.User]) -> bool:
    """Доступ к /mark_paid разрешён только @Evro_poop."""
    if not tg_user:
        return False
    uname = (tg_user.username or "").strip().lstrip("@").lower()
    return tg_user.id == MANUAL_PAY_ADMIN_ID or uname == MANUAL_PAY_ADMIN_USERNAME


def get_client_card_keyboard(client_id: int, username: Optional[str] = None) -> InlineKeyboardMarkup:
    if username:
        clean_user = username.strip().lstrip("@")
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"✉️ Написать @{clean_user}", url=f"https://t.me/{clean_user}")]
        ])
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 Профиль клиента", url=f"tg://user?id={client_id}")]
    ])


async def ensure_operator_topic(user_id: int, user_name: str, username: Optional[str]) -> Optional[int]:
    op_chat_id = get_operator_chat_id()
    if not op_chat_id:
        return None

    user = db.get_user(user_id)
    if user and user.get("thread_id"):
        return user["thread_id"]

    clean_name = (user_name or "Клиент").strip()[:20]
    topic_name = f"{clean_name} | @{username}" if username else f"{clean_name} | ID {user_id}"
    topic_name = topic_name[:128]

    try:
        topic = await bot.create_forum_topic(chat_id=op_chat_id, name=topic_name)
        thread_id = topic.message_thread_id
        db.set_user_thread_id(user_id, thread_id)
        return thread_id
    except Exception as e:
        logger.error(f"Не удалось создать форум-топик в чате {op_chat_id}: {e}")
        return None


async def _send_operator_message(
    chat_id: int,
    text_html: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    message_thread_id: Optional[int] = None,
) -> Optional[types.Message]:
    """Отправляет сообщение оператору/в топик; при BUTTON_USER_PRIVACY_RESTRICTED повторяет без кнопки."""
    kwargs: Dict[str, Any] = {"chat_id": chat_id, "text": text_html, "parse_mode": "HTML"}
    if message_thread_id is not None:
        kwargs["message_thread_id"] = message_thread_id
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup

    try:
        return await bot.send_message(**kwargs)
    except TelegramBadRequest as e:
        if reply_markup is not None and (
            "BUTTON_USER_PRIVACY_RESTRICTED" in str(e)
            or "reply_markup" in str(e).lower()
        ):
            logger.warning(f"Повторная отправка в чат {chat_id} без inline-кнопки ({e})")
            kwargs.pop("reply_markup", None)
            return await bot.send_message(**kwargs)
        raise


async def notify_admin_alert(
    text_html: str,
    user_id: Optional[int] = None,
    user_name: str = "Клиент",
    username: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
):
    """Отправляет статусное уведомление в админ-чат (операторам в ЛС и в форум-топик при его наличии)."""
    for oid in get_target_operators():
        try:
            sent_msg = await _send_operator_message(
                chat_id=oid,
                text_html=text_html,
                reply_markup=reply_markup,
            )
            if user_id and sent_msg:
                db.save_message_routing(sent_msg.message_id, oid, user_id)
        except Exception as e:
            logger.error(f"Не удалось отправить админ-уведомление оператору {oid}: {e}")

    op_chat_id = get_operator_chat_id()
    if op_chat_id and user_id:
        try:
            thread_id = await ensure_operator_topic(user_id, user_name, username)
            if thread_id:
                await _send_operator_message(
                    chat_id=op_chat_id,
                    message_thread_id=thread_id,
                    text_html=text_html,
                    reply_markup=reply_markup,
                )
        except Exception as e:
            logger.error(f"Ошибка отправки админ-уведомления в топик (user={user_id}): {e}")


async def forward_full_survey_to_specialist(
    app_id: int,
    user_id: int,
    user_name: str,
    username: Optional[str],
    full_survey_text: str,
    analysis_text: str,
    has_contra: bool,
    contra_flag: str,
    used_fallback: bool = False,
):
    """
    Отправляет полную анкету в админ-чат (личка операторов и топик группы).
    """
    header_lines = [f"🆕 <b>Новая анкета (до экрана оплаты) — Заявка №{app_id}</b>\n"]
    if has_contra and contra_flag:
        header_lines.append(f"🚨 <b>{html.escape(contra_flag)}</b>\n")

    user_link = f"<a href='tg://user?id={user_id}'>{html.escape(user_name)}</a>"
    header_lines.append(
        f"👤 {user_link} (<code>ID: {user_id}</code>)\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
    )

    body = "".join(header_lines) + html.escape(full_survey_text)
    if analysis_text:
        body += f"\n\n━━━━━━━━━━━━━━━━━━━━━\n{html.escape(analysis_text)}"
    parts = split_message_text(body, 4000)
    kb = get_client_card_keyboard(user_id, username=username)

    for oid in get_target_operators():
        try:
            for idx, p in enumerate(parts):
                markup = kb if idx == len(parts) - 1 else None
                sent_msg = await _send_operator_message(
                    chat_id=oid,
                    text_html=p,
                    reply_markup=markup,
                )
                if sent_msg:
                    db.save_message_routing(sent_msg.message_id, oid, user_id)
        except Exception as e:
            logger.error(f"Не удалось отправить заявку №{app_id} оператору {oid}: {e}")

    op_chat_id = get_operator_chat_id()
    if op_chat_id:
        try:
            thread_id = await ensure_operator_topic(user_id, user_name, username)
            if thread_id:
                first_msg = await _send_operator_message(
                    chat_id=op_chat_id,
                    message_thread_id=thread_id,
                    text_html=parts[0],
                    reply_markup=kb if len(parts) == 1 else None,
                )
                for idx, p in enumerate(parts[1:], start=1):
                    markup = kb if idx == len(parts) - 1 else None
                    await _send_operator_message(
                        chat_id=op_chat_id,
                        message_thread_id=thread_id,
                        text_html=p,
                        reply_markup=markup,
                    )
                if first_msg:
                    try:
                        await bot.pin_chat_message(chat_id=op_chat_id, message_id=first_msg.message_id)
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Ошибка при отправке заявки №{app_id} в топик: {e}")


# ================== ОБРАБОТЧИКИ /START И СТАРТА АНКЕТЫ ==================
@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    username = message.from_user.username
    db.upsert_user_basic(user_id, username=username)

    text_parts = (message.text or "").split(maxsplit=1)
    start_arg = text_parts[1].strip() if len(text_parts) > 1 else ""

    if start_arg.startswith("pay_wait_"):
        raw_app_id = start_arg[len("pay_wait_"):].strip()
        app_id = int(raw_app_id) if raw_app_id.isdigit() else (db.get_user(user_id) or {}).get("application_id")
        app_row = db.get_application(app_id) if app_id else None
        if app_row and app_row.get("payment_status") == "PAID_CONFIRMED":
            result_text = app_row.get("voice_reply") or ""
            pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "бронь 500 ₽ оплачена", result_text)
            await message.answer(
                f"Оплата получена, спасибо! Ваша заявка №{app_id} подтверждена. "
                "Нажмите кнопку ниже, чтобы перейти в диалог — я напишу вам для запроса фото и времени разбора:",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✉️ Перейти в диалог", url=pm_url)]
                ])
            )
        else:
            await message.answer(
                f"⏳ Вижу ваш возврат со страницы оплаты (Заявка №{app_id or '—'}).\n\n"
                "Ожидаем автоматическое подтверждение от платёжной системы (обычно в течение 1–2 минут) — "
                "подтверждение и кнопка для перехода в диалог придут сюда автоматически."
            )
        return

    if db.is_survey_completed(user_id):
        log_funnel(user_id, username, "start", "повторный вход (анкета уже заполнена)")
        await message.answer(
            "Здравствуйте! Ваша анкета уже принята.\n\n"
            "Если вы хотите пройти анкету заново, нажмите кнопку ниже:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Заполнить анкету заново", callback_data="restart_survey")]
            ])
        )
        return

    log_funnel(user_id, username, "start", "новый вход")
    await state.clear()
    await send_start_greeting(message, state)


@dp.message(Command("mark_paid"), StateFilter("*"))
async def cmd_mark_paid(message: types.Message):
    """Ручное подтверждение брони 500 ₽ (доступно только @Evro_poop)."""
    if not is_manual_pay_admin(message.from_user):
        return

    parts = (message.text or "").split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not arg:
        recent = db.get_unpaid_applications(limit=15)
        lines = [
            "Использование: <code>/mark_paid НОМЕР_ЗАЯВКИ</code>, "
            "<code>/mark_paid TG_ID</code> или <code>/mark_paid @username</code>.\n",
        ]
        if recent:
            lines.append("<b>Последние неподтверждённые заявки:</b>")
            for r in recent:
                u_part = f"@{html.escape(r['username'])}" if r.get("username") else f"id:{r['user_id']}"
                st = html.escape(r.get("payment_status") or "—")
                nm = html.escape(r.get("user_name") or "Клиент")
                lines.append(f"• №<b>{r['id']}</b> — {nm} ({u_part}) | <i>{st}</i>")
        else:
            lines.append("Неподтверждённых заявок сейчас нет.")
        await message.answer("\n".join(lines), parse_mode="HTML")
        return

    app_row = db.find_application_by_target(arg)
    if not app_row:
        await message.answer(
            f"❌ Заявка по запросу <code>{html.escape(arg)}</code> не найдена.",
            parse_mode="HTML"
        )
        return

    app_id = app_row["id"]
    user_id = app_row["user_id"]
    if app_row.get("payment_status") == "PAID_CONFIRMED":
        await message.answer(
            f"ℹ️ Заявка №<b>{app_id}</b> (<code>id:{user_id}</code>) уже имеет статус <b>PAID_CONFIRMED</b>.",
            parse_mode="HTML"
        )
        return

    manual_payment_id = f"manual-{app_id}-{user_id}-{int(now_msk().timestamp())}"
    client_sent, client_err = await _confirm_application_paid(
        app_id=app_id,
        user_id=user_id,
        payment_id=manual_payment_id,
        amount=BOOKING_AMOUNT,
        source_label="ручное подтверждение @Evro_poop",
    )

    u_tag = f"@{html.escape(app_row['username'])}" if app_row.get("username") else f"id:{user_id}"
    if client_sent:
        delivery_info = "✅ Клиенту отправлено подтверждение оплаты и кнопка диалога, пуши отменены."
    elif client_err == "blocked":
        delivery_info = "⚠️ Статус обновлён и пуши отменены, но клиент заблокировал бота (сообщение не доставлено)."
    else:
        delivery_info = f"⚠️ Статус обновлён и пуши отменены, но отправка клиенту не удалась: {html.escape(client_err)}"

    await message.answer(
        f"✅ <b>Заявка №{app_id}</b> ({html.escape(app_row.get('user_name') or 'Клиент')}, {u_tag}) переведена в <b>PAID_CONFIRMED</b>.\n"
        f"{delivery_info}",
        parse_mode="HTML"
    )


async def send_start_greeting(message: types.Message, state: FSMContext):
    await state.set_state(Form.waiting_for_start)
    log_funnel_from_message(message, "greeting", "экран приветствия с кнопкой")
    safe_offer = html.escape(OFFER_URL, quote=True)
    safe_consent = html.escape(CONSENT_URL, quote=True)
    caption = (
        "Привет. Я — Мария Мирославская.\n"
        "Здесь мы заканчиваем с хаосом в уходе. Только точная биохимия и доказательная космецевтика.\n\n"
        "Сейчас мы соберем ваш анамнез. Этот алгоритм заменяет первичную консультацию, "
        "поэтому отвечайте максимально честно — на базе этих данных я лично составлю ваш разбор кожи.\n\n"
        "Готовы выстроить правильную физиологию кожи?\n"
        "👇 Жмите кнопку ниже.\n\n"
        f"Нажимая кнопку, вы принимаете условия <a href='{safe_offer}'>Публичной оферты</a> "
        f"и даете <a href='{safe_consent}'>Согласие на обработку персональных данных</a>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Начать разбор кожи", callback_data="start_survey")]
    ])
    try:
        await message.answer_photo(photo=IMAGE_URL, caption=caption, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.warning(f"Не удалось отправить фото приветствия: {e}")
        await message.answer(caption, parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)


async def persist_survey_draft_and_schedule_push(user_id: int, state: FSMContext, waiting_voice_reply: bool = False):
    """Сохраняет черновик анкеты в SQLite и ставит/обновляет таймер пуша о брошенной анкете (~2.5 ч)."""
    existing_draft = db.get_survey_draft(user_id) or {}
    data = await state.get_data()
    already_sent = bool(data.get("abandoned_push_sent") or existing_draft.get("abandoned_push_sent"))
    draft = {
        "current_q": data.get("current_q", "q1"),
        "history_stack": data.get("history_stack", []),
        "selected_indices": data.get("selected_indices", {}),
        "answers": data.get("answers", {}),
        "voice_tag": data.get("voice_tag"),
        "medical_note": data.get("medical_note"),
        "allergy_note": data.get("allergy_note"),
        "user_name": data.get("user_name"),
        "client_age": data.get("client_age"),
        "client_city": data.get("client_city"),
        "client_contact": data.get("client_contact"),
        "waiting_voice_reply": waiting_voice_reply,
        "application_id": data.get("application_id"),
        "abandoned_push_sent": already_sent,
    }
    db.save_survey_draft(user_id, draft)
    if not already_sent:
        run_at = clamp_to_quiet_hours_msk(now_msk() + timedelta(hours=ABANDONED_DELAY_HOURS))
        db.schedule_push(user_id, None, "abandoned_survey", run_at.isoformat(), replace_pending=True)


@dp.callback_query(F.data.in_(["start_survey", "restart_survey"]))
async def process_start_survey(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    log_funnel(
        user_id,
        callback.from_user.username,
        "survey_start",
        f"кнопка={callback.data}"
    )
    db.cancel_pushes(user_id=user_id)
    db.clear_survey_draft(user_id)
    await state.clear()
    await state.update_data(
        current_q="q1",
        history_stack=[],
        selected_indices={},
        answers={},
    )
    await persist_survey_draft_and_schedule_push(user_id, state, waiting_voice_reply=False)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    await render_current_question(callback.message, state)


@dp.message(StateFilter(Form.waiting_for_start), F.text.in_(["▶️ СТАРТ", "СТАРТ", "Старт"]))
async def process_start_text(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    log_funnel(
        user_id,
        message.from_user.username,
        "survey_start",
        f"текст={message.text}"
    )
    db.cancel_pushes(user_id=user_id)
    db.clear_survey_draft(user_id)
    await state.clear()
    await state.update_data(
        current_q="q1",
        history_stack=[],
        selected_indices={},
        answers={},
    )
    await persist_survey_draft_and_schedule_push(user_id, state, waiting_voice_reply=False)
    await render_current_question(message, state)


@dp.callback_query(F.data == "resume_survey")
async def handle_resume_survey(callback: types.CallbackQuery, state: FSMContext):
    """Восстанавливает незавершённую анкету из БД по кнопке «Продолжить анкету»."""
    user_id = callback.from_user.id
    log_funnel(user_id, callback.from_user.username, "survey_resumed")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    draft = db.get_survey_draft(user_id)
    if not draft:
        await callback.answer()
        await send_start_greeting(callback.message, state)
        return

    await state.clear()
    await state.update_data(
        current_q=draft.get("current_q", "q1"),
        history_stack=draft.get("history_stack", []),
        selected_indices=draft.get("selected_indices", {}),
        answers=draft.get("answers", {}),
        voice_tag=draft.get("voice_tag"),
        medical_note=draft.get("medical_note"),
        allergy_note=draft.get("allergy_note"),
        user_name=draft.get("user_name"),
        client_age=draft.get("client_age"),
        client_city=draft.get("client_city"),
        client_contact=draft.get("client_contact"),
        application_id=draft.get("application_id"),
    )
    await callback.answer()

    if draft.get("waiting_voice_reply"):
        await state.set_state(Form.waiting_for_voice_reply)
        await callback.message.answer(
            "Напомню последний шаг: ответьте на вопрос из голосового сообщения выше (можно текстом или голосовым) 👇"
        )
        return

    await render_current_question(callback.message, state)


# ================== ОТРИСОВКА ТЕКУЩЕГО ВОПРОСА (1–19) ==================
async def render_current_question(message: types.Message, state: FSMContext):
    data = await state.get_data()
    q_id = data.get("current_q", "q1")
    history_stack: List[str] = data.get("history_stack", [])
    selected_indices: Dict[str, List[int]] = data.get("selected_indices", {})

    q_cfg = SURVEY_STEPS[q_id]
    q_type = q_cfg["type"]
    log_funnel_from_message(message, f"show_{q_id}", f"тип={q_type}")
    header = q_cfg.get("step_header", "")
    text = f"<b>{html.escape(header)}</b>\n\n{html.escape(q_cfg['text'])}" if header else html.escape(q_cfg["text"])

    if q_type in ("multi", "single"):
        await state.set_state(Form.survey_step)
        chosen = selected_indices.get(q_id, [])
        buttons = []

        for idx, (opt_label, _) in enumerate(q_cfg["options"]):
            if q_type == "multi":
                prefix = "✅" if idx in chosen else "⬜️"
                buttons.append([InlineKeyboardButton(text=f"{prefix} {opt_label}", callback_data=f"opt:{q_id}:{idx}")])
            else:
                buttons.append([InlineKeyboardButton(text=opt_label, callback_data=f"opt:{q_id}:{idx}")])

        if q_type == "multi":
            buttons.append([InlineKeyboardButton(text="Далее ➔", callback_data=f"done:{q_id}")])

        if history_stack:
            buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="nav:back")])

        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )

    elif q_type == "text":
        await state.set_state(Form.waiting_for_text)
        buttons = []
        if q_cfg.get("optional"):
            buttons.append([InlineKeyboardButton(text="Пропустить ➔", callback_data=f"skip:{q_id}")])
        if history_stack:
            buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="nav:back")])

        markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    elif q_type == "contact":
        await state.set_state(Form.waiting_for_text)
        reply_kb = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="📱 Поделиться контактом", request_contact=True)],
                [KeyboardButton(text="◀️ Назад")],
            ],
            resize_keyboard=True,
            one_time_keyboard=True
        )
        await message.answer(
            f"{text}\n\n<i>Нажмите кнопку «📱 Поделиться контактом» ниже или напишите номер телефона / @username вручную:</i>",
            parse_mode="HTML",
            reply_markup=reply_kb
        )


def get_next_question_id(q_id: str, chosen_idx: Optional[int] = None) -> Optional[str]:
    """Определяет следующий шаг с учетом ветвлений (п. 10, п. 11, п. 13 -> 13.1)."""
    if q_id == "q10":
        # 0: БАДы, 1: Лекарства (напишу ниже), 2: Ничего не принимаю
        if chosen_idx in (0, 1):
            return "q10_detail"
        return "q11"
    if q_id == "q10_detail":
        return "q11"
    if q_id == "q11":
        # 0: Нет аллергии, 1: Пищевая, 2: На косметику
        if chosen_idx in (1, 2):
            return "q11_detail"
        return "q12"
    if q_id == "q11_detail":
        return "q12"
    if q_id == "q13":
        # 0: Полная полка -> 13.1, 1: Базовый минимум -> 13.1, 2: Ухода нет -> сразу 14
        if chosen_idx in (0, 1):
            return "q13_1"
        return "q14"
    if q_id == "q13_1":
        return "q14"

    order = [
        "q1", "q2", "q3", "q4", "q5",
        "q6", "q7",
        "q8", "q9", "q10", "q11",
        "q12", "q13", "q14", "q15",
        "q16", "q17", "q18", "q19"
    ]
    if q_id in order:
        pos = order.index(q_id)
        if pos + 1 < len(order):
            return order[pos + 1]
    return None


async def advance_to_next(message: types.Message, state: FSMContext, next_q: Optional[str]):
    data = await state.get_data()
    current_q = data.get("current_q")
    history_stack: List[str] = list(data.get("history_stack", []))
    if current_q:
        history_stack.append(current_q)

    if next_q is None:
        await complete_survey_and_send_voice(message, state)
        return

    await state.update_data(current_q=next_q, history_stack=history_stack)
    await persist_survey_draft_and_schedule_push(message.chat.id, state, waiting_voice_reply=False)
    await render_current_question(message, state)


# ================== НАВИГАЦИЯ «НАЗАД» ==================
@dp.callback_query(F.data == "nav:back")
async def handle_nav_back_callback(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    history_stack: List[str] = list(data.get("history_stack", []))
    if not history_stack:
        await callback.answer()
        return

    current_q = data.get("current_q", "?")
    prev_q = history_stack.pop()
    log_funnel(callback.from_user.id, callback.from_user.username, "back", f"{current_q} -> {prev_q}")
    await state.update_data(current_q=prev_q, history_stack=history_stack)
    await persist_survey_draft_and_schedule_push(callback.from_user.id, state, waiting_voice_reply=False)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    await render_current_question(callback.message, state)


# ================== ОБРАБОТКА КНОПОК (SINGLE & MULTI) ==================
@dp.callback_query(StateFilter(Form.survey_step), F.data.startswith("opt:"))
async def handle_option_click(callback: types.CallbackQuery, state: FSMContext):
    _, q_id, idx_str = callback.data.split(":")
    idx = int(idx_str)

    data = await state.get_data()
    if data.get("current_q") != q_id:
        await callback.answer()
        return

    q_cfg = SURVEY_STEPS[q_id]
    q_type = q_cfg["type"]
    options = q_cfg["options"]
    selected_indices: Dict[str, List[int]] = dict(data.get("selected_indices", {}))
    answers: Dict[str, Any] = dict(data.get("answers", {}))

    if q_type == "single":
        selected_indices[q_id] = [idx]
        chosen_label, chosen_tag = options[idx]
        answers[q_id] = chosen_label
        log_funnel(callback.from_user.id, callback.from_user.username, f"ans_{q_id}", chosen_label, save_db=False)

        update_payload: Dict[str, Any] = {
            "selected_indices": selected_indices,
            "answers": answers,
        }
        if q_id == "q13":
            update_payload["voice_tag"] = chosen_tag  # voice_1, voice_2 или voice_3

        await state.update_data(**update_payload)
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.answer()
        next_q = get_next_question_id(q_id, chosen_idx=idx)
        await advance_to_next(callback.message, state, next_q)
        return

    # Мультивыбор
    chosen = list(selected_indices.get(q_id, []))
    exclusive_idx = q_cfg.get("exclusive_idx")

    if exclusive_idx is not None and idx == exclusive_idx:
        # Выбран взаимоисключающий вариант -> очищаем остальные и сразу идём дальше
        selected_indices[q_id] = [idx]
        answers[q_id] = options[idx][0]
        log_funnel(callback.from_user.id, callback.from_user.username, f"ans_{q_id}", options[idx][0], save_db=False)
        await state.update_data(selected_indices=selected_indices, answers=answers)
        try:
            await callback.message.delete()
        except Exception:
            pass
        await callback.answer()
        next_q = get_next_question_id(q_id)
        await advance_to_next(callback.message, state, next_q)
        return

    # Если выбран обычный вариант — снимаем взаимоисключающий, если он был выбран
    if exclusive_idx is not None and exclusive_idx in chosen:
        chosen.remove(exclusive_idx)

    if idx in chosen:
        chosen.remove(idx)
    else:
        chosen.append(idx)

    selected_indices[q_id] = sorted(chosen)
    await state.update_data(selected_indices=selected_indices)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    await render_current_question(callback.message, state)


@dp.callback_query(StateFilter(Form.survey_step), F.data.startswith("done:"))
async def handle_multi_done(callback: types.CallbackQuery, state: FSMContext):
    _, q_id = callback.data.split(":")
    data = await state.get_data()
    if data.get("current_q") != q_id:
        await callback.answer()
        return

    selected_indices: Dict[str, List[int]] = dict(data.get("selected_indices", {}))
    chosen = selected_indices.get(q_id, [])
    if not chosen:
        await callback.answer("Выберите хотя бы один вариант!", show_alert=True)
        return

    q_cfg = SURVEY_STEPS[q_id]
    options = q_cfg["options"]
    answers: Dict[str, Any] = dict(data.get("answers", {}))
    answers[q_id] = ", ".join(options[i][0] for i in chosen if 0 <= i < len(options))
    log_funnel(callback.from_user.id, callback.from_user.username, f"ans_{q_id}", answers[q_id], save_db=False)

    await state.update_data(answers=answers)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    next_q = get_next_question_id(q_id)
    await advance_to_next(callback.message, state, next_q)


# ================== ОБРАБОТКА ПРОПУСКА ОПЦИОНАЛЬНОГО УТОЧНЕНИЯ ==================
@dp.callback_query(StateFilter(Form.waiting_for_text), F.data.startswith("skip:"))
async def handle_skip_detail(callback: types.CallbackQuery, state: FSMContext):
    _, q_id = callback.data.split(":")
    data = await state.get_data()
    if data.get("current_q") != q_id:
        await callback.answer()
        return

    log_funnel(callback.from_user.id, callback.from_user.username, f"ans_{q_id}", "пропущено", save_db=False)
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    next_q = get_next_question_id(q_id)
    await advance_to_next(callback.message, state, next_q)


# ================== ОБРАБОТКА ТЕКСТОВЫХ ВОПРОСОВ И КОНТАКТА (10, 11, 13.1, 14, 16–19) ==================
@dp.message(StateFilter(Form.waiting_for_text))
async def handle_text_or_contact_answer(message: types.Message, state: FSMContext):
    data = await state.get_data()
    q_id = data.get("current_q")
    if not q_id:
        return

    # Обработка текстовой кнопки «◀️ Назад» на шаге 19 (где ReplyKeyboard)
    if message.text and message.text.strip() == "◀️ Назад":
        history_stack: List[str] = list(data.get("history_stack", []))
        if history_stack:
            prev_q = history_stack.pop()
            log_funnel(message.from_user.id, message.from_user.username, "back", f"{q_id} -> {prev_q}")
            await state.update_data(current_q=prev_q, history_stack=history_stack)
            await persist_survey_draft_and_schedule_push(message.from_user.id, state, waiting_voice_reply=False)
            rm_msg = await message.answer("Возвращаемся к предыдущему вопросу...", reply_markup=ReplyKeyboardRemove())
            try:
                await rm_msg.delete()
            except Exception:
                pass
            await render_current_question(message, state)
        return

    answers: Dict[str, Any] = dict(data.get("answers", {}))

    # Шаг 19: Контакт (кнопка «Поделиться контактом» или текст)
    if q_id == "q19":
        contact_value = ""
        if message.voice or message.audio or message.video_note:
            log_funnel(message.from_user.id, message.from_user.username, "validation_fail", "q19: прислано ГС/медиа вместо контакта")
            await message.answer(
                "🎙 Голосовые сообщения здесь не принимаются — пожалуйста, напишите ваш контакт текстом "
                "(номер телефона или @username) либо нажмите кнопку «📱 Поделиться контактом» 👇"
            )
            return
        if message.contact and message.contact.phone_number:
            phone = message.contact.phone_number.strip()
            if not phone.startswith("+") and phone.isdigit():
                phone = "+" + phone
            contact_value = phone
        elif message.text and len(message.text.strip()) >= 3:
            contact_value = message.text.strip()[:120]
        else:
            log_funnel(message.from_user.id, message.from_user.username, "validation_fail", "q19: некорректный формат контакта")
            await message.answer(
                "Пожалуйста, нажмите кнопку «📱 Поделиться контактом» или напишите номер телефона / @username:"
            )
            return

        answers["q19"] = contact_value
        log_funnel(message.from_user.id, message.from_user.username, "ans_q19", "контакт сохранён", save_db=False)
        await state.update_data(answers=answers, client_contact=contact_value)
        rm_msg = await message.answer("Контакт сохранён ✅", reply_markup=ReplyKeyboardRemove())
        try:
            await rm_msg.delete()
        except Exception:
            pass
        await advance_to_next(message, state, None)
        return

    # Если в вопросе со свободным ответом прислали голосовое / аудио / кружок
    if message.voice or message.audio or message.video_note:
        log_funnel(message.from_user.id, message.from_user.username, "validation_fail", f"{q_id}: прислано ГС/медиа вместо текста")
        await message.answer(
            "🎙 Голосовые сообщения здесь не принимаются — пожалуйста, напишите ваш ответ текстом ✍️"
        )
        return

    # Остальные текстовые вопросы требуют текстового сообщения
    if not message.text or not message.text.strip():
        log_funnel(message.from_user.id, message.from_user.username, "validation_fail", f"{q_id}: пустой/нетекстовый ответ")
        await message.answer("Пожалуйста, напишите ответ текстом:")
        return

    raw_text = message.text.strip()

    if q_id == "q10_detail":
        base_q10 = answers.get("q10", "Принимаю препараты/БАДы")
        answers["q10"] = f"{base_q10} — {raw_text[:250]}"
        log_funnel(message.from_user.id, message.from_user.username, "ans_q10_detail", f"len={len(raw_text)}", save_db=False)
        await state.update_data(answers=answers, medical_note=raw_text[:250])
        next_q = get_next_question_id("q10_detail")
        await advance_to_next(message, state, next_q)
        return

    if q_id == "q11_detail":
        base_q11 = answers.get("q11", "Есть аллергия")
        answers["q11"] = f"{base_q11} — {raw_text[:250]}"
        log_funnel(message.from_user.id, message.from_user.username, "ans_q11_detail", f"len={len(raw_text)}", save_db=False)
        await state.update_data(answers=answers, allergy_note=raw_text[:250])
        next_q = get_next_question_id("q11_detail")
        await advance_to_next(message, state, next_q)
        return

    if q_id == "q16":
        clean_name = re.sub(r"[^a-zA-Zа-яА-ЯёЁ\s-]", "", raw_text).strip()
        if len(clean_name) < 2:
            log_funnel(message.from_user.id, message.from_user.username, "validation_fail", "q16: некорректное имя")
            await message.answer("Пожалуйста, введите имя буквами (минимум 2 символа):")
            return
        user_name = clean_name[:30].title()
        answers["q16"] = user_name
        log_funnel(message.from_user.id, message.from_user.username, "ans_q16", user_name, save_db=False)
        db.upsert_user_basic(message.from_user.id, username=message.from_user.username, user_name=user_name)
        await state.update_data(answers=answers, user_name=user_name)
        await advance_to_next(message, state, get_next_question_id("q16"))
        return

    if q_id == "q17":
        digits = re.sub(r"\D", "", raw_text)
        if not digits or not (10 <= int(digits) <= 105):
            log_funnel(message.from_user.id, message.from_user.username, "validation_fail", f"q17: некорректный возраст ({raw_text[:30]})")
            await message.answer("Пожалуйста, укажите возраст полных лет числом (например, 29):")
            return
        answers["q17"] = f"{digits} лет"
        log_funnel(message.from_user.id, message.from_user.username, "ans_q17", f"{digits} лет", save_db=False)
        await state.update_data(answers=answers, client_age=digits)
        await advance_to_next(message, state, get_next_question_id("q17"))
        return

    if q_id == "q18":
        if len(raw_text) < 2:
            log_funnel(message.from_user.id, message.from_user.username, "validation_fail", "q18: слишком короткий город")
            await message.answer("Пожалуйста, укажите ваш город проживания:")
            return
        city = raw_text[:80]
        answers["q18"] = city
        log_funnel(message.from_user.id, message.from_user.username, "ans_q18", city, save_db=False)
        await state.update_data(answers=answers, client_city=city)
        await advance_to_next(message, state, get_next_question_id("q18"))
        return

    # q13_1 и q14
    answers[q_id] = raw_text[:1000]
    log_funnel(message.from_user.id, message.from_user.username, f"ans_{q_id}", f"len={len(raw_text)}", save_db=False)
    await state.update_data(answers=answers)
    await advance_to_next(message, state, get_next_question_id(q_id))


# ================== ЗАВЕРШЕНИЕ АНКЕТЫ И ОТПРАВКА ГОЛОСОВОГО ==================
async def complete_survey_and_send_voice(message: types.Message, state: FSMContext):
    data = await state.get_data()
    user_id = message.chat.id
    username = message.chat.username

    selected_indices: Dict[str, List[int]] = data.get("selected_indices", {})
    answers: Dict[str, Any] = data.get("answers", {})
    tags = collect_all_tags(selected_indices)

    has_contra, contra_flag, contra_list = evaluate_contraindications(selected_indices)
    voice_tag = data.get("voice_tag") or "voice_3"
    user_name = data.get("user_name") or answers.get("q16") or "Клиент"
    care_answer = answers.get("q13", "Не указан")
    client_age = data.get("client_age") or answers.get("q17", "")
    client_city = data.get("client_city") or answers.get("q18", "")
    client_contact = data.get("client_contact") or answers.get("q19", "")
    medical_note = data.get("medical_note")
    allergy_note = data.get("allergy_note")

    analysis_text = generate_skin_analysis(user_name, tags, contra_list=contra_list)

    # Сохраняем заявку в БД и получаем уникальный номер Заявка №...
    app_id = db.save_survey_results(
        user_id=user_id,
        username=username,
        user_name=user_name,
        tags=tags,
        care_answer=care_answer,
        medical_note=medical_note,
        allergy_note=allergy_note,
        answers_dict=answers,
        analysis_text=analysis_text,
        has_contraindications=has_contra,
        contraindications_flag=contra_flag,
        contraindications_list=contra_list,
        voice_tag=voice_tag,
        client_age=client_age,
        client_city=client_city,
        client_contact=client_contact,
    )

    logger.info(f"✅ Анкета Заявка №{app_id} сохранена для пользователя {user_id} ({user_name}), voice_tag={voice_tag}")
    log_funnel(user_id, username, "survey_done", f"Заявка №{app_id}, уход={voice_tag}, противопоказания={has_contra}")

    # 1. Сообщение перед голосовым строго по ТЗ
    await message.answer("Сейчас запишу вам голосовое, в конце будет вопрос, ответьте на него")

    # 2. Имитация записи голосового
    try:
        await bot.send_chat_action(chat_id=user_id, action="record_voice")
    except Exception:
        pass
    await asyncio.sleep(2.0)

    # 3. Отправка нужного голосового (№1, №2 или №3 в зависимости от выбора в п. 13)
    saved_file_id = db.get_setting(f"voice_file_id_{voice_tag}")
    voice_sent = False
    if saved_file_id:
        try:
            await message.answer_voice(voice=saved_file_id)
            voice_sent = True
        except Exception as e:
            logger.warning(f"Не удалось отправить voice по file_id ({voice_tag}): {e}")

    if not voice_sent:
        voice_path = get_voice_path_for_tag(voice_tag)
        if voice_path and os.path.isfile(voice_path):
            try:
                await message.answer_voice(voice=FSInputFile(voice_path))
                voice_sent = True
            except Exception as ve:
                logger.warning(f"Ошибка answer_voice ({ve}), пробуем answer_audio...")
                try:
                    await message.answer_audio(audio=FSInputFile(voice_path))
                    voice_sent = True
                except Exception as ae:
                    logger.error(f"Ошибка answer_audio ({ae}) для {voice_tag}")
        else:
            logger.error(f"Файл голосового сообщения не найден для тега {voice_tag}: {voice_path}")

    if voice_sent:
        log_funnel(user_id, username, "voice_sent", f"Заявка №{app_id}, tag={voice_tag}")
    else:
        log_funnel(user_id, username, "voice_error", f"Заявка №{app_id}, tag={voice_tag}")

    # Снимаем все незавершённые пуши прошлых заявок этого пользователя
    db.cancel_pushes(user_id=user_id, push_types=["unpaid_1", "unpaid_2", "admin_24h"])

    # 4. Переводим клиентку в ожидание ответа на вопрос из голосового
    await state.set_state(Form.waiting_for_voice_reply)
    await state.update_data(
        application_id=app_id,
        user_id=user_id,
        user_name=user_name,
        username=username,
        has_contra=has_contra,
        contra_flag=contra_flag,
        contra_list=contra_list,
        answers=answers,
        analysis_text=analysis_text,
    )
    await persist_survey_draft_and_schedule_push(user_id, state, waiting_voice_reply=True)


# ================== ФИНАЛ ВОРОНКИ: ОТВЕТ КЛИЕНТА НА ГОЛОСОВОЕ ==================
def _load_lead_context(
    user_id: int,
    tg_username: Optional[str],
    tg_first_name: Optional[str],
    state_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Собирает данные заявки из FSM state или БД (устойчиво к перезапуску бота)."""
    user_info = db.get_user(user_id) or {}
    app_id = state_data.get("application_id") or user_info.get("application_id") or user_id
    app_row = db.get_application(app_id) if app_id else None

    user_name = (
        state_data.get("user_name")
        or user_info.get("user_name")
        or tg_first_name
        or "Клиент"
    )
    username = tg_username or state_data.get("username") or user_info.get("username")
    has_contra = bool(state_data.get("has_contra") or user_info.get("has_contraindications"))
    contra_flag = (
        state_data.get("contra_flag")
        or user_info.get("contraindications_flag")
        or (CONTRAINDICATION_RED_FLAG if has_contra else "")
    )
    contra_list = (
        state_data.get("contra_list")
        or (app_row.get("contraindications_list") if app_row else "")
        or ""
    )

    answers = state_data.get("answers")
    if not answers:
        raw_ans = (app_row.get("answers_json") if app_row else None) or user_info.get("answers_json")
        if raw_ans:
            try:
                answers = json.loads(raw_ans)
            except Exception:
                answers = {}
    answers = answers or {}

    analysis_text = state_data.get("analysis_text") or user_info.get("analysis_text") or ""
    voice_reply = (
        state_data.get("voice_reply")
        or (app_row.get("voice_reply") if app_row else None)
        or user_info.get("voice_reply")
        or ""
    )

    return {
        "app_id": app_id,
        "user_id": user_id,
        "user_name": user_name,
        "username": username,
        "has_contra": has_contra,
        "contra_flag": contra_flag,
        "contra_list": contra_list,
        "answers": answers,
        "analysis_text": analysis_text,
        "voice_reply": voice_reply,
        "voice_reply_msg_id": state_data.get("voice_reply_msg_id"),
        "voice_reply_chat_id": state_data.get("voice_reply_chat_id"),
    }


async def schedule_unpaid_booking_pushes(user_id: int, app_id: int):
    """Планирует до 2 пушей клиентке о брошенной броне и 1 админ-алерт через 24 ч."""
    # Снимаем любые прежние незавершённые пуши (от старых заявок или черновиков),
    # чтобы одна и та же клиентка не получала дубли по двум разным заявкам.
    db.cancel_pushes(user_id=user_id)
    base_now = now_msk()
    if db.count_sent_pushes(user_id, app_id, ["unpaid_1", "unpaid_2"]) < 2:
        t1 = clamp_to_quiet_hours_msk(base_now + timedelta(hours=UNPAID_1_DELAY_HOURS))
        t2 = clamp_to_quiet_hours_msk(base_now + timedelta(hours=UNPAID_2_DELAY_HOURS))
        if t2 <= t1:
            t2 = clamp_to_quiet_hours_msk(t1 + timedelta(hours=20))
        db.schedule_push(user_id, app_id, "unpaid_1", t1.isoformat(), replace_pending=True)
        db.schedule_push(user_id, app_id, "unpaid_2", t2.isoformat(), replace_pending=True)

    t_admin = clamp_to_quiet_hours_msk(base_now + timedelta(hours=ADMIN_24H_DELAY_HOURS))
    db.schedule_push(user_id, app_id, "admin_24h", t_admin.isoformat(), replace_pending=True)


async def send_booking_final_screen(target_message: types.Message, app_id: int, user_id: int):
    """Показывает единый финальный экран с бронью 500 ₽ и 2 кнопками."""
    kb = await build_booking_keyboard(app_id, user_id, question_first=False)
    await target_message.answer(BOOKING_SCREEN_TEXT, reply_markup=kb)


@dp.message(StateFilter(Form.waiting_for_voice_reply))
async def process_voice_reply(message: types.Message, state: FSMContext):
    data = await state.get_data()
    user_id = message.from_user.id
    user_info = db.get_user(user_id) or {}
    app_id = data.get("application_id") or user_info.get("application_id") or user_id

    if message.text:
        reply_text = message.text.strip()
        msg_id_to_copy = None
        chat_id_to_copy = None
    elif message.voice:
        reply_text = "Голосовой ответ записан в боте"
        msg_id_to_copy = message.message_id
        chat_id_to_copy = message.chat.id
    elif message.video_note:
        reply_text = "Видеоответ (кружок) записан в боте"
        msg_id_to_copy = message.message_id
        chat_id_to_copy = message.chat.id
    else:
        reply_text = (message.caption or f"[{message.content_type}]").strip()
        msg_id_to_copy = message.message_id
        chat_id_to_copy = message.chat.id

    log_funnel(
        user_id,
        message.from_user.username,
        "voice_reply",
        f"Заявка №{app_id}, тип={message.content_type}, len={len(reply_text)}"
    )

    # Сохраняем ответ на ГС, ставим статус NEW, снимаем черновик и пуш недозаполнения
    db.update_application_voice_reply(app_id, user_id, reply_text)
    db.update_application_payment_status(app_id, user_id, "NEW")
    db.clear_survey_draft(user_id)
    db.cancel_pushes(user_id=user_id, push_types=["abandoned_survey"])
    db.save_chat_message(
        client_id=user_id,
        sender_type="client",
        sender_id=user_id,
        text=reply_text,
        media_type=str(message.content_type or "text")
    )

    # Сразу отправляем полную карточку заявки в админ-чат (статус NEW)
    ctx = _load_lead_context(user_id, message.from_user.username, message.from_user.first_name, {
        **data,
        "application_id": app_id,
        "voice_reply": reply_text,
        "voice_reply_msg_id": msg_id_to_copy,
        "voice_reply_chat_id": chat_id_to_copy,
    })
    full_survey_text = build_readable_survey_blocks(
        app_id=app_id,
        user_id=user_id,
        username=ctx["username"],
        answers=ctx["answers"],
        has_contra=ctx["has_contra"],
        contra_flag=ctx["contra_flag"],
        contra_list=ctx["contra_list"],
        voice_reply=reply_text,
        payment_status="🆕 NEW (ожидает бронь 500 ₽)",
    )
    try:
        await forward_full_survey_to_specialist(
            app_id=app_id,
            user_id=user_id,
            user_name=ctx["user_name"],
            username=ctx["username"],
            full_survey_text=full_survey_text,
            analysis_text=ctx["analysis_text"],
            has_contra=ctx["has_contra"],
            contra_flag=ctx["contra_flag"],
            used_fallback=False,
        )
        log_funnel(user_id, ctx["username"], "specialist_forwarded", f"Заявка №{app_id}, статус=NEW")
        if msg_id_to_copy and chat_id_to_copy:
            for oid in get_target_operators():
                try:
                    await bot.copy_message(chat_id=oid, from_chat_id=chat_id_to_copy, message_id=msg_id_to_copy)
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Ошибка пересылки заявки №{app_id} в админ-чат: {e}")

    # Планируем пуши о броне (500 ₽) и админ-алерт 24 ч
    await schedule_unpaid_booking_pushes(user_id, app_id)

    # Показываем единый финальный экран с 2 кнопками
    await state.set_state(Form.waiting_for_payment_ready)
    await state.update_data(application_id=app_id, voice_reply=reply_text)
    await send_booking_final_screen(message, app_id, user_id)
    log_funnel(user_id, message.from_user.username, "pay_screen", f"Заявка №{app_id}")


async def _process_question_before_payment(
    target_message: types.Message,
    state: FSMContext,
    tg_user: types.User,
    app_id: Optional[int],
):
    """Сценарий А: клиентка нажала «💬 Есть вопрос перед оплатой»."""
    user_id = tg_user.id
    user_info = db.get_user(user_id) or {}
    if not app_id:
        app_id = user_info.get("application_id") or user_id

    app_row = db.get_application(app_id) if app_id else None
    current_status = (app_row.get("payment_status") if app_row else None) or user_info.get("payment_status") or ""
    result_text = (app_row.get("voice_reply") if app_row else None) or user_info.get("voice_reply") or ""
    user_name = (app_row.get("user_name") if app_row else None) or user_info.get("user_name") or tg_user.first_name or "Клиент"
    username = tg_user.username or (app_row.get("username") if app_row else None) or user_info.get("username")

    if current_status == "PAID_CONFIRMED":
        pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "бронь 500 ₽ оплачена", result_text)
        await target_message.answer(
            f"Ваша бронь по заявке №{app_id} уже оплачена и подтверждена! Нажмите кнопку ниже, чтобы перейти в диалог:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Перейти в диалог", url=pm_url)]
            ])
        )
        return

    already_question = (current_status == "QUESTION")
    db.update_application_payment_status(app_id, user_id, "QUESTION")
    db.cancel_pushes(user_id=user_id, application_id=app_id)
    db.cancel_pushes(user_id=user_id, push_types=["abandoned_survey"])
    db.clear_survey_draft(user_id)
    await state.clear()

    log_funnel(user_id, username, "pay_question", f"Заявка №{app_id}")

    if not already_question:
        u_tag = f"@{html.escape(username)}" if username else f"id:{user_id}"
        await notify_admin_alert(
            text_html=f"❓ <b>Есть вопрос перед оплатой — Заявка №{app_id}</b> ({u_tag})",
            user_id=user_id,
            user_name=user_name,
            username=username,
            reply_markup=get_client_card_keyboard(user_id, username=username),
        )

    pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "есть вопрос перед оплатой", result_text)
    await target_message.answer(
        QUESTION_REPLY_TEXT,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✉️ Задать вопрос в личке", url=pm_url)]
        ])
    )
    log_funnel(user_id, username, "pm_button_sent", f"Заявка №{app_id}, сценарий=QUESTION")


@dp.callback_query(F.data.startswith("booking_question:"))
async def handle_booking_question_callback(callback: types.CallbackQuery, state: FSMContext):
    raw_id = callback.data.split(":", 1)[1]
    app_id = int(raw_id) if raw_id.isdigit() else None
    await callback.answer()
    await _process_question_before_payment(callback.message, state, callback.from_user, app_id)


@dp.callback_query(F.data.startswith("pay_ready:"))
@dp.callback_query(F.data == "reconsider_paid_review")
async def handle_legacy_payment_callbacks(callback: types.CallbackQuery, state: FSMContext):
    """Обратная совместимость для старых кнопок в истории переписки."""
    data_str = callback.data or ""
    user = callback.from_user
    user_info = db.get_user(user.id) or {}
    app_id = user_info.get("application_id") or user.id
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer()

    if data_str == "pay_ready:question":
        await _process_question_before_payment(callback.message, state, user, app_id)
        return

    await state.set_state(Form.waiting_for_payment_ready)
    await state.update_data(application_id=app_id)
    await send_booking_final_screen(callback.message, app_id, user.id)


@dp.message(StateFilter(Form.waiting_for_payment_ready))
async def process_payment_ready_text(message: types.Message, state: FSMContext):
    user_id = message.from_user.id
    user_info = db.get_user(user_id) or {}
    data = await state.get_data()
    app_id = data.get("application_id") or user_info.get("application_id") or user_id
    app_row = db.get_application(app_id) if app_id else None
    p_status = (app_row.get("payment_status") if app_row else None) or user_info.get("payment_status") or ""

    if p_status == "PAID_CONFIRMED":
        result_text = (app_row.get("voice_reply") if app_row else None) or user_info.get("voice_reply") or ""
        await state.clear()
        pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "бронь 500 ₽ оплачена", result_text)
        await message.answer(
            f"Ваша бронь по заявке №{app_id} подтверждена! Нажмите кнопку ниже, чтобы перейти в диалог:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Перейти в диалог", url=pm_url)]
            ])
        )
        return

    log_funnel(
        user_id,
        message.from_user.username,
        "pay_text_instead_of_btn",
        (message.text or f"[{message.content_type}]")[:100]
    )
    kb = await build_booking_keyboard(app_id, user_id)
    await message.answer(
        f"Пожалуйста, используйте кнопки ниже для внесения брони или вопроса 👇\n\n{BOOKING_SCREEN_TEXT}",
        reply_markup=kb,
    )


# ================== КОМАНДЫ ОПЕРАТОРА: ЭКСПОРТ ТАБЛИЦЫ И НАСТРОЙКА ГОЛОСОВЫХ ==================
@dp.message(Command("export"))
async def cmd_export_csv(message: types.Message):
    """Выгружает таблицу всех заявок в CSV с красным флагом противопоказаний."""
    if not message.from_user or not is_operator(message.from_user.id):
        return

    rows = db.get_all_applications()
    if not rows:
        await message.answer("Пока нет заполненных заявок.")
        return

    output = StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow([
        "Заявка №",
        "Красный флаг",
        "Противопоказания (п.8)",
        "User ID",
        "Username",
        "Имя (п.16)",
        "Возраст (п.17)",
        "Город (п.18)",
        "Контакт (п.19)",
        "Текущий уход (п.13)",
        "Тег голосового",
        "Ответ на голосовое",
        "Статус брони (500 ₽)",
        "Дата",
        "Полные ответы (JSON)",
    ])

    for r in rows:
        writer.writerow([
            f"Заявка №{r['id']}",
            r.get("contraindications_flag") or "",
            r.get("contraindications_list") or "",
            r.get("user_id") or "",
            f"@{r['username']}" if r.get("username") else "",
            r.get("user_name") or "",
            r.get("client_age") or "",
            r.get("client_city") or "",
            r.get("client_contact") or "",
            r.get("care_answer") or "",
            r.get("voice_tag") or "",
            r.get("voice_reply") or "",
            r.get("payment_status") or "",
            r.get("created_at") or "",
            r.get("answers_json") or "",
        ])

    csv_bytes = ("\ufeff" + output.getvalue()).encode("utf-8")
    doc = BufferedInputFile(csv_bytes, filename="anketa_applications.csv")
    await message.answer_document(
        document=doc,
        caption=f"📊 Выгрузка заявок ({len(rows)} шт.). В колонке «Красный флаг» отмечены клиенты с противопоказаниями."
    )


@dp.message(Command("stats", "funnel"))
async def cmd_funnel_stats(message: types.Message):
    """Показывает оператору воронку прохождения анкеты и точки отвала по шагам."""
    if not message.from_user or not is_operator(message.from_user.id):
        return

    stats = db.get_funnel_stats()
    total_users = stats["total_users"]
    unique_by_step = stats["unique_by_step"]
    stuck_counts = stats["stuck_counts"]

    if not total_users:
        await message.answer(
            "📊 По воронке пока нет накопленных событий (статистика начинает собираться с момента включения логирования)."
        )
        return

    ordered_keys = [
        "start", "greeting", "survey_start",
        "show_q1", "show_q2", "show_q3", "show_q4", "show_q5",
        "show_q6", "show_q7", "show_q8", "show_q9",
        "show_q10", "show_q10_detail", "show_q11", "show_q11_detail",
        "show_q12", "show_q13", "show_q13_1", "show_q14", "show_q15",
        "show_q16", "show_q17", "show_q18", "show_q19",
        "survey_done", "voice_sent", "voice_reply",
        "pay_screen", "pay_yes", "pay_question",
        "pm_button_sent",
        "push_abandoned", "survey_resumed", "push_unpaid_1", "push_unpaid_2", "push_admin_24h",
    ]

    lines = [f"📊 <b>ВОРОНКА БОТА «АНКЕТА»</b> (всего зашло: <b>{total_users}</b>)\n"]
    for key in ordered_keys:
        cnt = unique_by_step.get(key, 0)
        if cnt == 0 and key in ("show_q10_detail", "show_q11_detail", "show_q13_1", "pay_details", "pay_question"):
            continue
        pct = round((cnt / total_users) * 100) if total_users else 0
        label = FUNNEL_STEP_LABELS.get(key, key)
        lines.append(f"• {html.escape(label)}: <b>{cnt}</b> ({pct}%)")

    lines.append("\n📉 <b>Где сейчас остановились / отвалились пользователи:</b>")
    for key, cnt in list(stuck_counts.items())[:12]:
        label = FUNNEL_STEP_LABELS.get(key, key)
        lines.append(f"• {html.escape(label)}: <b>{cnt}</b> чел.")

    text = "\n".join(lines)
    for part in split_message_text(text, 4000):
        await message.answer(part, parse_mode="HTML")


@dp.message(F.voice, F.caption.regexp(r"^/set_voice\s+[123]$"))
async def cmd_set_voice(message: types.Message):
    """Позволяет специалисту привязать голосовое №1, №2 или №3 прямо в Telegram по file_id."""
    if not message.from_user or not is_operator(message.from_user.id):
        return
    num = message.caption.strip().split()[-1]
    tag = f"voice_{num}"
    db.set_setting(f"voice_file_id_{tag}", message.voice.file_id)
    await message.reply(f"✅ Голосовое №{num} ({tag}) успешно сохранено и будет отправляться клиентам!")


# ================== РЕЖИМ ЖИВОГО ДИАЛОГА: ТОПИКИ И ЛС ==================
@dp.message(F.chat.type.in_(["group", "supergroup"]))
async def handle_operator_chat_message(message: types.Message):
    op_chat_id = get_operator_chat_id()

    if message.text and message.text.strip().startswith("/set_group"):
        if message.from_user and message.from_user.id in OWNER_IDS:
            db.set_setting("operator_chat_id", str(message.chat.id))
            await message.reply(
                f"✅ Группа успешно установлена как операторская!\nID: <code>{message.chat.id}</code>",
                parse_mode="HTML"
            )
            return

    if op_chat_id and message.chat.id != op_chat_id:
        return

    thread_id = message.message_thread_id
    if not thread_id or (message.from_user and message.from_user.is_bot):
        return

    text_content = message.text or message.caption or ""
    if message.media_group_id and message.media_group_id in IGNORED_MEDIA_GROUPS:
        return

    if text_content.strip().startswith("#"):
        if message.media_group_id:
            IGNORED_MEDIA_GROUPS.add(message.media_group_id)
            asyncio.create_task(_expire_media_group(message.media_group_id))
        return

    user = db.get_user_by_thread_id(thread_id)
    if not user:
        return

    user_id = user["user_id"]
    try:
        await bot.copy_message(chat_id=user_id, from_chat_id=message.chat.id, message_id=message.message_id)
    except TelegramForbiddenError:
        await bot.send_message(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            text="⚠️ Сообщение не доставлено: пользователь заблокировал бота."
        )
    except Exception as e:
        await bot.send_message(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            text=f"❌ Ошибка отправки клиенту: {e}"
        )


async def _expire_media_group(media_group_id: str):
    await asyncio.sleep(30)
    IGNORED_MEDIA_GROUPS.discard(media_group_id)


@dp.message(F.chat.type == "private")
async def handle_private_message(message: types.Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state is not None:
        return

    sender_id = message.from_user.id
    if is_operator(sender_id):
        target_client_id = None
        if message.reply_to_message:
            target_client_id = db.get_client_by_operator_msg_id(
                message.reply_to_message.message_id,
                sender_id
            )
        if target_client_id:
            text_content = message.text or message.caption or ""
            if text_content.strip().startswith("#"):
                return
            try:
                await bot.copy_message(chat_id=target_client_id, from_chat_id=message.chat.id, message_id=message.message_id)
            except TelegramForbiddenError:
                await message.answer("⚠️ Сообщение не доставлено: пользователь заблокировал бота.")
            except Exception as e:
                await message.answer(f"❌ Ошибка отправки клиенту: {e}")
        return

    draft = db.get_survey_draft(sender_id)
    if draft and draft.get("waiting_voice_reply"):
        await state.update_data(**draft)
        await state.set_state(Form.waiting_for_voice_reply)
        await process_voice_reply(message, state)
        return

    if not db.is_survey_completed(sender_id):
        if draft:
            await message.answer(
                PUSH_ABANDONED_TEXT,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Продолжить анкету", callback_data="resume_survey")]
                ])
            )
            return
        log_funnel(sender_id, message.from_user.username, "private_msg", "без завершённой анкеты")
        await message.answer("Чтобы начать, пожалуйста, нажмите /start для прохождения разбора кожи.")
        return

    user_info = db.get_user(sender_id) or {}
    app_id = user_info.get("application_id") or sender_id
    app_row = db.get_application(app_id) if app_id else None
    p_status = (app_row.get("payment_status") if app_row else None) or user_info.get("payment_status") or ""
    result_text = (app_row.get("voice_reply") if app_row else None) or user_info.get("voice_reply") or ""

    if p_status == "PAID_CONFIRMED":
        log_funnel(sender_id, message.from_user.username, "private_msg", "повторная выдача кнопки ЛС (PAID_CONFIRMED)")
        pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "бронь 500 ₽ оплачена", result_text)
        await message.answer(
            f"Ваша бронь по заявке №{app_id} подтверждена! Нажмите кнопку ниже, чтобы перейти в диалог:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Перейти в диалог", url=pm_url)]
            ])
        )
        return

    if p_status == "QUESTION":
        log_funnel(sender_id, message.from_user.username, "private_msg", "повторная выдача кнопки ЛС (QUESTION)")
        pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "есть вопрос перед оплатой", result_text)
        await message.answer(
            QUESTION_REPLY_TEXT,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Задать вопрос в личке", url=pm_url)]
            ])
        )
        return

    if p_status in ("Да, готова", "Хочу сначала уточнить детали"):
        log_funnel(sender_id, message.from_user.username, "private_msg", f"повторная выдача кнопки ЛС (legacy status={p_status})")
        clean_op = (OPERATOR_PERSONAL_USERNAME or "miroslavskayaboks").strip().lstrip("@")
        await message.answer(
            "Мы общаемся с вами в личных сообщениях 🤍\n\n"
            "Нажмите кнопку ниже, чтобы перейти в диалог со мной:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💬 Написать Марии в ЛС", url=f"https://t.me/{clean_op}")]
            ])
        )
        return

    log_funnel(sender_id, message.from_user.username, "private_msg", "повторный показ экрана брони 500 ₽")
    await state.set_state(Form.waiting_for_payment_ready)
    await state.update_data(application_id=app_id)
    await send_booking_final_screen(message, app_id, sender_id)
    log_funnel(sender_id, message.from_user.username, "pay_screen", "восстановлен после сообщения в ЛС")


async def _confirm_application_paid(
    app_id: int,
    user_id: int,
    payment_id: str,
    amount: int,
    source_label: str = "Prodamus",
) -> tuple[bool, str]:
    """Фиксирует оплату, отменяет пуши, уведомляет Марию/админов и отправляет клиенту кнопку диалога."""
    app_row = db.get_application(app_id)
    user_row = db.get_user(user_id) or {}

    db.save_payment(payment_id, app_id, user_id, amount)
    db.update_application_payment_status(app_id, user_id, "PAID_CONFIRMED")
    db.cancel_pushes(user_id=user_id)
    db.clear_survey_draft(user_id)

    username = (app_row.get("username") if app_row else None) or user_row.get("username")
    user_name = (app_row.get("user_name") if app_row else None) or user_row.get("user_name") or "Клиент"
    result_text = (app_row.get("voice_reply") if app_row else None) or user_row.get("voice_reply") or ""

    log_funnel(user_id, username, "pay_yes", f"Заявка №{app_id}, {amount} ₽ ({source_label})")

    u_tag = f"@{html.escape(username)}" if username else f"id:{user_id}"
    await notify_admin_alert(
        text_html=f"✅ <b>ОПЛАТА ПОДТВЕРЖДЕНА ({html.escape(source_label)}) — Заявка №{app_id}</b>, {amount} ₽, {u_tag}",
        user_id=user_id,
        user_name=user_name,
        username=username,
        reply_markup=get_client_card_keyboard(user_id, username=username),
    )

    pm_url = build_status_pm_url(OPERATOR_PERSONAL_USERNAME, app_id, "бронь 500 ₽ оплачена", result_text)
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"Оплата получена, спасибо! Ваша заявка №{app_id} подтверждена. "
                "Нажмите кнопку ниже, чтобы перейти в диалог — я напишу вам для запроса фото и времени разбора:"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✉️ Перейти в диалог", url=pm_url)]
            ]),
        )
        log_funnel(user_id, username, "pm_button_sent", f"Заявка №{app_id}, сценарий=PAID_CONFIRMED")
        return True, ""
    except TelegramForbiddenError:
        logger.warning(f"Клиент {user_id} заблокировал бота при подтверждении оплаты Заявки №{app_id}")
        return False, "blocked"
    except Exception as e:
        logger.error(f"Ошибка отправки подтверждения оплаты клиенту {user_id}: {e}")
        return False, str(e)


# ================== PRODAMUS WEBHOOK И ПЛАНИРОВЩИК ПУШЕЙ ==================
async def prodamus_webhook(request: web.Request) -> web.Response:
    """Обрабатывает webhook от Prodamus (формат и проверка подписи аналогично cosmetic_bot)."""
    try:
        post_data = dict(await request.post())
        logger.info(
            f"📥 Prodamus webhook: order_num={post_data.get('order_num')!r}, "
            f"order_id={post_data.get('order_id')!r}, "
            f"payment_status={post_data.get('payment_status')!r}"
        )

        if not PRODAMUS_SECRET:
            logger.error("Prodamus webhook: PRODAMUS_SECRET не задан")
            return web.Response(status=500, text="Prodamus secret not configured")

        received_sign = (
            post_data.pop("signature", None)
            or post_data.pop("sign", None)
            or request.headers.get("Sign")
            or request.headers.get("sign")
            or request.headers.get("Signature")
        )
        if not received_sign:
            logger.warning("Prodamus webhook: отсутствует подпись")
            return web.Response(status=403, text="No signature")

        nested_data = parse_bracket_form(post_data)
        if not HmacHelper.verify(nested_data, PRODAMUS_SECRET, received_sign):
            logger.warning("Prodamus webhook: неверная подпись")
            return web.Response(status=403, text="Invalid signature")

        payment_status_val = (post_data.get("payment_status") or post_data.get("status") or "").strip().lower()
        if payment_status_val == "success":
            order_id = ""
            for candidate in (post_data.get("order_num"), post_data.get("order_id")):
                if candidate and str(candidate).startswith("anketa-"):
                    order_id = str(candidate)
                    break
            if not order_id:
                order_id = str(post_data.get("order_num") or post_data.get("order_id") or "")

            parts = order_id.split("-")
            if len(parts) >= 3 and parts[0] == "anketa" and parts[1].isdigit() and parts[2].isdigit():
                app_id = int(parts[1])
                user_id = int(parts[2])
                amount = int(float(post_data.get("sum", BOOKING_AMOUNT) or BOOKING_AMOUNT))

                app_row = db.get_application(app_id)
                # Защита от дублей (идемпотентность по ТЗ)
                if (app_row and app_row.get("payment_status") == "PAID_CONFIRMED") or db.check_payment_exists(order_id):
                    logger.info(f"⏭ Prodamus duplicate webhook ignored: order_id={order_id!r}, app_id={app_id}")
                    return web.Response(text="success")

                await _confirm_application_paid(
                    app_id=app_id,
                    user_id=user_id,
                    payment_id=order_id,
                    amount=amount,
                    source_label="Prodamus",
                )

        return web.Response(text="success")
    except Exception as e:
        logger.error(f"Prodamus webhook error: {e}")
        return web.Response(status=500, text="Error")


async def push_worker():
    """Фоновый планировщик автонапоминаний с окном тишины 11:00–20:00 МСК и защитой от блокировок."""
    logger.info("⏰ Планировщик пуш-уведомлений запущен (окно 11:00–20:00 МСК)")
    while True:
        try:
            current_msk = now_msk()
            due = db.get_due_pushes(current_msk.isoformat())
            for p in due:
                push_id = p["id"]
                user_id = p["user_id"]
                app_id = p.get("application_id")
                push_type = p["push_type"]

                # Тихие часы (11:00–20:00 МСК) для клиентских пушей
                if push_type in ("abandoned_survey", "unpaid_1", "unpaid_2"):
                    if current_msk.hour < 11 or current_msk.hour >= 20:
                        next_slot = clamp_to_quiet_hours_msk(current_msk)
                        db.reschedule_push(push_id, next_slot.isoformat())
                        continue

                user_row = db.get_user(user_id) or {}
                latest_app_id = user_row.get("application_id")
                app_row = db.get_application(app_id) if app_id else None
                app_status = (app_row.get("payment_status") if app_row else None) or user_row.get("payment_status") or ""
                username = (app_row.get("username") if app_row else None) or user_row.get("username")

                if push_type == "abandoned_survey":
                    draft = db.get_survey_draft(user_id)
                    draft_app_id = draft.get("application_id") if draft else None
                    draft_app = db.get_application(draft_app_id) if draft_app_id else None
                    if (
                        not draft
                        or draft.get("abandoned_push_sent")
                        or user_row.get("payment_status") in ("PAID_CONFIRMED", "QUESTION", "BLOCKED")
                        or (draft_app and draft_app.get("payment_status") in ("NEW", "PAID_CONFIRMED", "QUESTION", "BLOCKED"))
                    ):
                        db.mark_push_status(push_id, "cancelled")
                        continue
                    try:
                        await bot.send_message(
                            chat_id=user_id,
                            text=PUSH_ABANDONED_TEXT,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                [InlineKeyboardButton(text="Продолжить анкету", callback_data="resume_survey")]
                            ]),
                        )
                        draft["abandoned_push_sent"] = True
                        db.save_survey_draft(user_id, draft)
                        db.mark_push_status(push_id, "sent")
                        log_funnel(user_id, username, "push_abandoned")
                    except TelegramForbiddenError:
                        logger.warning(f"Пользователь {user_id} заблокировал бота (push=abandoned_survey)")
                        db.update_application_payment_status(app_id, user_id, "BLOCKED")
                        db.mark_push_status(push_id, "cancelled")
                        db.cancel_pushes(user_id=user_id)
                    except Exception as e:
                        logger.warning(f"Ошибка отправки abandoned_survey клиенту {user_id}: {e}")

                elif push_type in ("unpaid_1", "unpaid_2"):
                    if (
                        app_status != "NEW"
                        or not app_id
                        or (latest_app_id and app_id != latest_app_id)
                        or db.count_sent_pushes(user_id, app_id, [push_type]) >= 1
                        or db.count_sent_pushes(user_id, app_id, ["unpaid_1", "unpaid_2"]) >= 2
                    ):
                        db.mark_push_status(push_id, "cancelled")
                        continue
                    text = PUSH_UNPAID_1_TEXT if push_type == "unpaid_1" else PUSH_UNPAID_2_TEXT
                    kb = await build_booking_keyboard(
                        app_id,
                        user_id,
                        question_first=(push_type == "unpaid_2"),
                    )
                    try:
                        await bot.send_message(chat_id=user_id, text=text, reply_markup=kb)
                        db.mark_push_status(push_id, "sent")
                        log_funnel(
                            user_id,
                            username,
                            "push_unpaid_1" if push_type == "unpaid_1" else "push_unpaid_2",
                            f"Заявка №{app_id}"
                        )
                    except TelegramForbiddenError:
                        logger.warning(f"Пользователь {user_id} заблокировал бота (push={push_type}, Заявка №{app_id})")
                        db.update_application_payment_status(app_id, user_id, "BLOCKED")
                        db.mark_push_status(push_id, "cancelled")
                        db.cancel_pushes(user_id=user_id, application_id=app_id)
                    except Exception as e:
                        logger.warning(f"Ошибка отправки {push_type} клиенту {user_id}: {e}")

                elif push_type == "admin_24h":
                    if (
                        app_status != "NEW"
                        or not app_id
                        or (latest_app_id and app_id != latest_app_id)
                        or db.count_sent_pushes(user_id, app_id, ["admin_24h"]) >= 1
                    ):
                        db.mark_push_status(push_id, "cancelled")
                        continue
                    user_name = (app_row.get("user_name") if app_row else None) or user_row.get("user_name") or "Клиент"
                    try:
                        await notify_admin_alert(
                            text_html=f"⏳ <b>Заявка №{app_id}</b> — дошла до оплаты, но за 24 ч не оплатила и не нажала кнопку.",
                            user_id=user_id,
                            user_name=user_name,
                            username=username,
                            reply_markup=get_client_card_keyboard(user_id, username=username),
                        )
                        db.mark_push_status(push_id, "sent")
                        log_funnel(user_id, username, "push_admin_24h", f"Заявка №{app_id}")
                    except Exception as e:
                        logger.warning(f"Ошибка отправки admin_24h для Заявки №{app_id}: {e}")
                else:
                    db.mark_push_status(push_id, "cancelled")
        except Exception as e:
            logger.error(f"Ошибка в push_worker: {e}")

        await asyncio.sleep(30)


# ================== СТАРТ ПРИЛОЖЕНИЯ ==================
async def main():
    if BOT_TOKEN.startswith("0000000000:"):
        logger.error("❌ Невозможно запустить бота без настоящего BOT_TOKEN!")
        return
    db.init_db()
    if db.get_setting("voice_files_version") != "2026-12-26-ogg":
        for _tag in ("voice_1", "voice_2", "voice_3"):
            db.set_setting(f"voice_file_id_{_tag}", "")
        db.set_setting("voice_files_version", "2026-12-26-ogg")
    await get_bot_username()

    asyncio.create_task(push_worker())

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="Anketa Bot Webhook Server Running OK"))
    app.router.add_get("/prodamus_webhook", lambda r: web.Response(text="Anketa Bot Webhook Server Running OK"))
    app.router.add_post("/prodamus_webhook", prodamus_webhook)
    app.router.add_post("/", prodamus_webhook)
    runner = web.AppRunner(app)
    await runner.setup()

    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logger.info(f"🌐 Webhook-сервер Prodamus запущен на порту {port}")

    logger.info("🚀 Бот «Анкета» запущен.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())