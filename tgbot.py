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
from io import StringIO
from typing import Optional, List, Dict, Any, Set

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
    "pay_screen": "Показан вопрос про 1 500 ₽",
    "pay_yes": "Нажато «Да, готова» (1 500 ₽)",
    "pay_details": "Нажато «Уточнить детали»",
    "pay_question": "Нажато «Уточнить свой вопрос в ЛС»",
    "pay_no": "ОТВАЛ: «Нет, не готова» (1 500 ₽)",
    "pay_reconsider": "Возврат к вопросу 1 500 ₽",
    "pm_button_sent": "Выдана кнопка «ОТПРАВИТЬ АНКЕТУ»",
    "specialist_forwarded": "Анкета отправлена специалисту",
    "back": "Возврат «Назад»",
    "validation_fail": "Ошибка ввода на шаге",
    "pay_text_instead_of_btn": "Текст вместо кнопки 1 500 ₽",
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
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/kosmetologmiros").strip() or "https://t.me/kosmetologmiros"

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


# ================== КВАЛИФИКАЦИЯ НА СТАРТОВЫЙ РАЗБОР (1 500 ₽) ==================
PAYMENT_READY_TEXT = (
    "Анкета — это первый ориентир. Чтобы не собирать уход наугад и не тратить бюджет на средства, "
    "которые не сработают или дадут реакцию, дальше мы идём в Стартовый разбор (1 500 ₽).\n\n"
    "На нём я смотрю вашу кожу по фото при дневном свете, разбираю составы всех средств, которые "
    "уже стоят на полке (что оставить, что убрать, а что конфликтует), и раскладываю по полочкам "
    "план действий именно под ваши задачи и бюджет.\n\n"
    "💡 Если после разбора вы решите заказать индивидуальный бокс ухода, эти 1 500 ₽ полностью "
    "вычтутся из его стоимости. Если захотите покупать средства сами — можно будет добрать готовую схему (+1 000 ₽).\n\n"
    "Готовы перейти к стартовому разбору?"
)

PAYMENT_DETAILS_TEXT = (
    "📌 <b>Что входит в «Стартовый разбор» (1 500 ₽):</b>\n"
    "• Оценка состояния кожи по фото при дневном свете;\n"
    "• Разбор составов всех ваших средств на полке: что оставить, что убрать, а что конфликтует;\n"
    "• Пошаговый план действий под ваши задачи и бюджет.\n\n"
    "💡 При заказе индивидуального бокса 1 500 ₽ полностью вычтутся из его стоимости. "
    "Если решите покупать средства сами — можно будет добрать готовую схему (+1 000 ₽).\n\n"
    "Готовы перейти к стартовому разбору?"
)

PAID_DECLINE_TEXT = (
    "Спасибо за честность 🤍\n\n"
    "Личная консультация и подробный разбор ваших средств проходят в формате "
    "«Стартового разбора» (1 500 ₽).\n\n"
    "А пока можете заглянуть в мой Telegram-канал — там я регулярно разбираю составы, "
    "частые ошибки в уходе и показываю реальные кейсы.\n\n"
    "Если решите пойти на разбор позже — просто нажмите кнопку ниже 👇"
)


def get_payment_ready_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, готова", callback_data="pay_ready:yes")],
        [InlineKeyboardButton(text="Нет, не готова", callback_data="pay_ready:no")],
        [InlineKeyboardButton(text="Хочу сначала уточнить детали", callback_data="pay_ready:details")],
    ])


def get_payment_details_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, готова (1 500 ₽)", callback_data="pay_ready:yes")],
        [InlineKeyboardButton(text="💬 Уточнить свой вопрос в ЛС", callback_data="pay_ready:question")],
        [InlineKeyboardButton(text="Нет, пока не готова", callback_data="pay_ready:no")],
    ])


def get_payment_decline_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Хочу на стартовый разбор (1 500 ₽)", callback_data="reconsider_paid_review")],
        [InlineKeyboardButton(text="📢 Перейти в Telegram-канал", url=CHANNEL_URL)],
    ])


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
        "text": "19. Удобный контакт для связи (номер телефона для WhatsApp / Telegram или ваш @miroslavskayaboks)",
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
    Отправляет полную анкету специалисту в личку и рабочий канал/топик.
    При срабатывании технической страховки (used_fallback=True) добавляет пометку об этом.
    """
    header_lines = []
    if has_contra and contra_flag:
        header_lines.append(f"🚨 <b>{html.escape(contra_flag)}</b>\n")

    if used_fallback:
        header_lines.append(
            "📎 <i>Автопересылка полной анкеты (анкета превысила лимит ссылки кнопки, "
            "клиентке выдана короткая кнопка с номером заявки).</i>\n"
        )

    user_link = f"<a href='tg://user?id={user_id}'>{html.escape(user_name)}</a>"
    header_lines.append(
        f"📋 <b>НОВАЯ ЗАЯВКА №{app_id}</b> | {user_link} (<code>ID: {user_id}</code>)\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
    )

    body = "".join(header_lines) + html.escape(full_survey_text) + f"\n\n━━━━━━━━━━━━━━━━━━━━━\n{html.escape(analysis_text)}"
    parts = split_message_text(body, 4000)
    kb = get_client_card_keyboard(user_id, username=username)

    for oid in get_target_operators():
        try:
            for idx, p in enumerate(parts):
                markup = kb if idx == len(parts) - 1 else None
                sent_msg = await bot.send_message(
                    chat_id=oid,
                    text=p,
                    parse_mode="HTML",
                    reply_markup=markup
                )
                db.save_message_routing(sent_msg.message_id, oid, user_id)
        except Exception as e:
            logger.error(f"Не удалось отправить заявку №{app_id} оператору {oid}: {e}")

    op_chat_id = get_operator_chat_id()
    if op_chat_id:
        try:
            thread_id = await ensure_operator_topic(user_id, user_name, username)
            if thread_id:
                first_msg = await bot.send_message(
                    chat_id=op_chat_id,
                    message_thread_id=thread_id,
                    text=parts[0],
                    parse_mode="HTML"
                )
                for idx, p in enumerate(parts[1:], start=1):
                    markup = kb if idx == len(parts) - 1 else None
                    await bot.send_message(
                        chat_id=op_chat_id,
                        message_thread_id=thread_id,
                        text=p,
                        parse_mode="HTML",
                        reply_markup=markup
                    )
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

    if db.is_survey_completed(user_id):
        log_funnel(user_id, username, "start", "повторный вход (анкета уже заполнена)")
        await message.answer(
            "Здравствуйте! Ваша анкета уже принята.\n\n"
            "Если вы хотите пройти анкету заново, нажмите кнопку ниже:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Заполнить анкету заново", callback_data="restart_survey")],
                [InlineKeyboardButton(text="📢 Мой Telegram-канал", url=CHANNEL_URL)],
            ])
        )
        return

    log_funnel(user_id, username, "start", "новый вход")
    await state.clear()
    await send_start_greeting(message, state)


async def send_start_greeting(message: types.Message, state: FSMContext):
    await state.set_state(Form.waiting_for_start)
    log_funnel_from_message(message, "greeting", "экран приветствия с кнопкой")
    safe_channel_url = html.escape(CHANNEL_URL, quote=True)
    caption = (
        f'Привет. Я — <a href="{safe_channel_url}">Мария Мирославская</a>.\n'
        "Здесь мы заканчиваем с хаосом в уходе. Только точная биохимия и доказательная космецевтика.\n\n"
        "Сейчас мы соберем ваш анамнез. Этот алгоритм заменяет первичную консультацию, "
        "поэтому отвечайте максимально честно — на базе этих данных я лично составлю ваш разбор кожи.\n\n"
        "Готовы выстроить правильную физиологию кожи?\n"
        "👇 Жмите кнопку ниже."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Начать разбор кожи", callback_data="start_survey")]
    ])
    try:
        await message.answer_photo(photo=IMAGE_URL, caption=caption, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        logger.warning(f"Не удалось отправить фото приветствия: {e}")
        await message.answer(caption, parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)


@dp.callback_query(F.data.in_(["start_survey", "restart_survey"]))
async def process_start_survey(callback: types.CallbackQuery, state: FSMContext):
    log_funnel(
        callback.from_user.id,
        callback.from_user.username,
        "survey_start",
        f"кнопка={callback.data}"
    )
    await state.clear()
    await state.update_data(
        current_q="q1",
        history_stack=[],
        selected_indices={},
        answers={},
    )
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
    await render_current_question(callback.message, state)


@dp.message(StateFilter(Form.waiting_for_start), F.text.in_(["▶️ СТАРТ", "СТАРТ", "Старт"]))
async def process_start_text(message: types.Message, state: FSMContext):
    log_funnel(
        message.from_user.id,
        message.from_user.username,
        "survey_start",
        f"текст={message.text}"
    )
    await state.clear()
    await state.update_data(
        current_q="q1",
        history_stack=[],
        selected_indices={},
        answers={},
    )
    await render_current_question(message, state)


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
            f"{text}\n\n<i>Нажмите кнопку «📱 Поделиться контактом» ниже или напишите номер телефона / @miroslavskayaboks вручную:</i>",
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
                "(номер телефона или @miroslavskayaboks) либо нажмите кнопку «📱 Поделиться контактом» 👇"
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
                "Пожалуйста, нажмите кнопку «📱 Поделиться контактом» или напишите номер телефона / @miroslavskayaboks:"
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


async def finalize_paid_lead_to_specialist(
    target_message: types.Message,
    state: FSMContext,
    user: types.User,
    payment_status_label: str,
):
    """Сохраняет статус готовности к оплате, выдает кнопку в ЛС и пересылает анкету специалисту."""
    data = await state.get_data()
    ctx = _load_lead_context(user.id, user.username, user.first_name, data)

    app_id = ctx["app_id"]
    user_id = ctx["user_id"]
    reply_text = ctx["voice_reply"]

    db.update_application_payment_status(app_id, user_id, payment_status_label)
    await state.clear()

    full_survey_text = build_readable_survey_blocks(
        app_id=app_id,
        user_id=user_id,
        username=ctx["username"],
        answers=ctx["answers"],
        has_contra=ctx["has_contra"],
        contra_flag=ctx["contra_flag"],
        contra_list=ctx["contra_list"],
        voice_reply=reply_text,
        payment_status=payment_status_label,
    )

    button_url, used_fallback = build_final_button_url(
        operator_username=OPERATOR_PERSONAL_USERNAME,
        app_id=app_id,
        full_survey_text=full_survey_text,
        voice_reply=reply_text,
        payment_status=payment_status_label,
    )

    final_text = (
        "Готово! Остался один шаг, чтобы мы могли продолжить🤍\n"
        "Жми кнопку ниже — откроется наш чат, а твоя анкета и ответы уже будут вставлены в сообщение. "
        "Просто нажми «Отправить» 👇"
    )
    final_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="ОТПРАВИТЬ АНКЕТУ", url=button_url)]
    ])

    try:
        await target_message.answer(final_text, reply_markup=final_kb)
        log_funnel(user_id, ctx["username"], "pm_button_sent", f"Заявка №{app_id}, статус={payment_status_label}, fallback={used_fallback}")
    except TelegramBadRequest as e:
        logger.warning(f"TelegramBadRequest при отправке финальной кнопки ({e}), переключаемся на короткую ссылку")
        used_fallback = True
        clean_op = (OPERATOR_PERSONAL_USERNAME or "miroslavskayaboks").strip().lstrip("@")
        short_msg = (
            f"Здравствуйте! Заполнила анкету в боте (Заявка №{app_id} — {payment_status_label}). "
            f"Хочу такой результат: {reply_text[:180]}"
        )
        safe_url = f"https://t.me/{clean_op}?text=" + urllib.parse.quote(short_msg)
        await target_message.answer(
            final_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="ОТПРАВИТЬ АНКЕТУ", url=safe_url)]
            ])
        )
        log_funnel(user_id, ctx["username"], "pm_button_sent", f"Заявка №{app_id}, статус={payment_status_label}, fallback=True(TelegramBadRequest)")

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
            used_fallback=used_fallback,
        )
        log_funnel(user_id, ctx["username"], "specialist_forwarded", f"Заявка №{app_id}, статус={payment_status_label}")
        if ctx.get("voice_reply_msg_id") and ctx.get("voice_reply_chat_id"):
            for oid in get_target_operators():
                try:
                    await bot.copy_message(
                        chat_id=oid,
                        from_chat_id=ctx["voice_reply_chat_id"],
                        message_id=ctx["voice_reply_msg_id"],
                    )
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Ошибка пересылки заявки №{app_id} специалисту: {e}")


@dp.message(StateFilter(Form.waiting_for_voice_reply))
async def process_voice_reply(message: types.Message, state: FSMContext):
    data = await state.get_data()
    user_id = message.from_user.id
    user_info = db.get_user(user_id) or {}
    app_id = data.get("application_id") or user_info.get("application_id") or user_id

    # Фиксируем текст ответа клиентки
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

    # Сохраняем ответ в БД
    db.update_application_voice_reply(app_id, user_id, reply_text)
    db.save_chat_message(
        client_id=user_id,
        sender_type="client",
        sender_id=user_id,
        text=reply_text,
        media_type=str(message.content_type or "text")
    )

    # Переводим на квалификационный вопрос о готовности к «Стартовому разбору» (1 500 ₽)
    await state.set_state(Form.waiting_for_payment_ready)
    await state.update_data(
        application_id=app_id,
        voice_reply=reply_text,
        voice_reply_msg_id=msg_id_to_copy,
        voice_reply_chat_id=chat_id_to_copy,
    )

    await message.answer(PAYMENT_READY_TEXT, reply_markup=get_payment_ready_keyboard())
    log_funnel(user_id, message.from_user.username, "pay_screen", f"Заявка №{app_id}")


@dp.callback_query(F.data.startswith("pay_ready:"))
async def handle_payment_ready_callback(callback: types.CallbackQuery, state: FSMContext):
    action = callback.data.split(":", 1)[1]
    user = callback.from_user

    try:
        await callback.message.delete()
    except Exception:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    if action == "yes":
        log_funnel(user.id, user.username, "pay_yes", "готова оплатить 1 500 ₽")
        await callback.answer()
        await finalize_paid_lead_to_specialist(callback.message, state, user, "Да, готова")
        return

    if action == "question":
        log_funnel(user.id, user.username, "pay_question", "переход в ЛС для уточнения вопроса")
        await callback.answer()
        await finalize_paid_lead_to_specialist(callback.message, state, user, "Хочу сначала уточнить детали")
        return

    if action == "details":
        log_funnel(user.id, user.username, "pay_details", "открыла карточку деталей 1 500 ₽")
        await state.set_state(Form.waiting_for_payment_ready)
        await callback.answer()
        await callback.message.answer(
            PAYMENT_DETAILS_TEXT,
            parse_mode="HTML",
            reply_markup=get_payment_details_keyboard(),
        )
        return

    if action == "no":
        data = await state.get_data()
        user_info = db.get_user(user.id) or {}
        app_id = data.get("application_id") or user_info.get("application_id")
        log_funnel(user.id, user.username, "pay_no", f"Заявка №{app_id} — отказ от 1 500 ₽")
        db.update_application_payment_status(app_id, user.id, "Нет, не готова")
        await state.clear()
        await callback.answer()
        await callback.message.answer(PAID_DECLINE_TEXT, reply_markup=get_payment_decline_keyboard())
        return

    await callback.answer()


@dp.callback_query(F.data == "reconsider_paid_review")
async def handle_reconsider_paid_review(callback: types.CallbackQuery, state: FSMContext):
    user_info = db.get_user(callback.from_user.id) or {}
    log_funnel(
        callback.from_user.id,
        callback.from_user.username,
        "pay_reconsider",
        f"Заявка №{user_info.get('application_id')}"
    )
    await state.set_state(Form.waiting_for_payment_ready)
    await state.update_data(application_id=user_info.get("application_id"))
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer()
    await callback.message.answer(PAYMENT_READY_TEXT, reply_markup=get_payment_ready_keyboard())
    log_funnel(callback.from_user.id, callback.from_user.username, "pay_screen", "повторный показ после отказа")


@dp.message(StateFilter(Form.waiting_for_payment_ready))
async def process_payment_ready_text(message: types.Message):
    log_funnel(
        message.from_user.id,
        message.from_user.username,
        "pay_text_instead_of_btn",
        (message.text or f"[{message.content_type}]")[:100]
    )
    await message.answer(
        f"Пожалуйста, выберите один из вариантов кнопкой ниже 👇\n\n{PAYMENT_READY_TEXT}",
        reply_markup=get_payment_ready_keyboard(),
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
        "Готовность (1 500 ₽)",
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
        "pay_screen", "pay_yes", "pay_details", "pay_question", "pay_no",
        "pm_button_sent",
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

    if not db.is_survey_completed(sender_id):
        log_funnel(sender_id, message.from_user.username, "private_msg", "без завершённой анкеты")
        await message.answer("Чтобы начать, пожалуйста, нажмите /start для прохождения разбора кожи.")
        return

    user_info = db.get_user(sender_id) or {}
    p_status = user_info.get("payment_status") or ""

    if p_status == "Нет, не готова":
        log_funnel(sender_id, message.from_user.username, "private_msg", "после отказа на 1 500 ₽ (без ЛС)")
        await message.answer(PAID_DECLINE_TEXT, reply_markup=get_payment_decline_keyboard())
        return

    if p_status not in ("Да, готова", "Хочу сначала уточнить детали"):
        log_funnel(sender_id, message.from_user.username, "private_msg", "не пройден фильтр 1 500 ₽ -> повторный показ")
        await state.set_state(Form.waiting_for_payment_ready)
        await state.update_data(application_id=user_info.get("application_id"))
        await message.answer(PAYMENT_READY_TEXT, reply_markup=get_payment_ready_keyboard())
        log_funnel(sender_id, message.from_user.username, "pay_screen", "восстановлен после сообщения в ЛС")
        return

    log_funnel(sender_id, message.from_user.username, "private_msg", f"повторная выдача кнопки ЛС (status={p_status})")

    clean_op = (OPERATOR_PERSONAL_USERNAME or "miroslavskayaboks").strip().lstrip("@")
    kb_to_maria = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💬 Написать Марии в ЛС", url=f"https://t.me/{clean_op}")]
    ])
    await message.answer(
        "Мы общаемся с вами в личных сообщениях 🤍\n\n"
        "Нажмите кнопку ниже, чтобы перейти в диалог со мной:",
        reply_markup=kb_to_maria
    )


# ================== СТАРТ ПРИЛОЖЕНИЯ ==================
async def main():
    if BOT_TOKEN.startswith("0000000000:"):
        logger.error("❌ Невозможно запустить бота без настоящего BOT_TOKEN!")
        return
    db.init_db()
    logger.info("🚀 Бот «Анкета» запущен.")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())