"""
Модуль базы данных SQLite для проекта «Анкета» (tgbot).
Управляет пользователями, уникальной нумерацией заявок (Заявка №...),
соответствием User ID <-> Topic ID в Telegram, сохранением анкет и настройками.
"""

import os
import json
import sqlite3
import logging
from datetime import datetime
from typing import Optional, Dict, Any, List

logger = logging.getLogger(__name__)

DB_PATH = os.path.join(os.getenv("DATA_DIR") or os.path.dirname(os.path.abspath(__file__)), "tgbot.db")


class ClosingConnection:
    """Обертка над соединением sqlite3 с автоматическим закрытием (close) при выходе из with."""
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        return self.conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.conn.close()


def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return ClosingConnection(conn)


def init_db():
    with get_connection() as conn:
        cursor = conn.cursor()

        # Таблица пользователей и их топиков
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                user_name TEXT,
                thread_id INTEGER UNIQUE,
                survey_completed INTEGER DEFAULT 0,
                application_id INTEGER,
                has_contraindications INTEGER DEFAULT 0,
                contraindications_flag TEXT,
                voice_tag TEXT,
                client_age TEXT,
                client_city TEXT,
                client_contact TEXT,
                voice_reply TEXT,
                tags TEXT,
                care_answer TEXT,
                medical_note TEXT,
                allergy_note TEXT,
                answers_json TEXT,
                analysis_text TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        """)

        # Безопасная миграция существующей таблицы users
        new_user_columns = [
            ("application_id", "INTEGER"),
            ("has_contraindications", "INTEGER DEFAULT 0"),
            ("contraindications_flag", "TEXT"),
            ("voice_tag", "TEXT"),
            ("client_age", "TEXT"),
            ("client_city", "TEXT"),
            ("client_contact", "TEXT"),
            ("voice_reply", "TEXT"),
            ("payment_status", "TEXT"),
            ("draft_json", "TEXT"),
        ]
        for col_name, col_type in new_user_columns:
            try:
                cursor.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
            except sqlite3.OperationalError:
                pass

        # Таблица заявок с автоинкрементным уникальным номером (Заявка №...)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                user_name TEXT,
                has_contraindications INTEGER DEFAULT 0,
                contraindications_flag TEXT,
                contraindications_list TEXT,
                voice_tag TEXT,
                care_answer TEXT,
                client_age TEXT,
                client_city TEXT,
                client_contact TEXT,
                answers_json TEXT,
                analysis_text TEXT,
                voice_reply TEXT,
                payment_status TEXT,
                created_at TEXT,
                updated_at TEXT
            )
        """)
        try:
            cursor.execute("ALTER TABLE applications ADD COLUMN payment_status TEXT")
        except sqlite3.OperationalError:
            pass
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_applications_user_id ON applications(user_id)
        """)

        # Индекс для быстрого поиска пользователя по thread_id
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_thread_id ON users(thread_id)
        """)

        # Таблица системных настроек (например, operator_chat_id)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # Таблица активных диалогов (Оператор <-> Клиент)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS active_dialogs (
                operator_id INTEGER,
                client_id INTEGER,
                is_focused INTEGER DEFAULT 1,
                window_msg_id INTEGER,
                started_at TEXT,
                PRIMARY KEY (operator_id, client_id)
            )
        """)
        try:
            cursor.execute("ALTER TABLE active_dialogs ADD COLUMN window_msg_id INTEGER")
        except sqlite3.OperationalError:
            pass

        # Таблица маршрутизации сообщений для ответа через Reply (свайп)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS message_routing (
                operator_msg_id INTEGER,
                operator_id INTEGER,
                client_id INTEGER,
                created_at TEXT,
                PRIMARY KEY (operator_msg_id, operator_id)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_routing_client ON message_routing(client_id)
        """)

        # Таблица истории сообщений каждого диалога
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id INTEGER,
                sender_type TEXT,
                sender_id INTEGER,
                text TEXT,
                media_type TEXT DEFAULT 'text',
                created_at TEXT
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_history_client ON chat_history(client_id)
        """)

        # Таблица событий воронки для аналитики отвалов по шагам
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS funnel_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                step_key TEXT NOT NULL,
                step_label TEXT,
                detail TEXT,
                created_at TEXT
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_funnel_user_step ON funnel_events(user_id, step_key)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_funnel_created ON funnel_events(created_at)
        """)

        # Таблица оплат Prodamus (для идемпотентности webhook)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                payment_id TEXT PRIMARY KEY,
                application_id INTEGER,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        # Таблица отложенных автонапоминаний (пуши)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_pushes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                application_id INTEGER,
                push_type TEXT NOT NULL,
                scheduled_at TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_pushes_status_time ON scheduled_pushes(status, scheduled_at)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_pushes_user_app ON scheduled_pushes(user_id, application_id)
        """)
        conn.commit()
    logger.info("База данных tgbot.db инициализирована.")


def get_user(user_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_user_by_thread_id(thread_id: int) -> Optional[Dict[str, Any]]:
    if not thread_id:
        return None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE thread_id = ?", (thread_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def upsert_user_basic(user_id: int, username: Optional[str] = None, user_name: Optional[str] = None):
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO users (user_id, username, user_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                user_name = COALESCE(excluded.user_name, users.user_name),
                updated_at = excluded.updated_at
        """, (user_id, username, user_name, now, now))
        conn.commit()


def save_survey_results(
    user_id: int,
    username: Optional[str],
    user_name: str,
    tags: List[str],
    care_answer: str,
    medical_note: Optional[str],
    allergy_note: Optional[str],
    answers_dict: Dict[str, Any],
    analysis_text: str,
    has_contraindications: bool = False,
    contraindications_flag: str = "",
    contraindications_list: str = "",
    voice_tag: str = "voice_3",
    client_age: str = "",
    client_city: str = "",
    client_contact: str = "",
    voice_reply: Optional[str] = None,
    existing_application_id: Optional[int] = None,
) -> int:
    """
    Сохраняет результаты анкеты в таблицы applications и users.
    Возвращает уникальный номер заявки (application_id).
    """
    now = datetime.now().isoformat()
    tags_json = json.dumps(tags, ensure_ascii=False)
    answers_json = json.dumps(answers_dict, ensure_ascii=False)
    contra_int = 1 if has_contraindications else 0

    with get_connection() as conn:
        cursor = conn.cursor()

        if existing_application_id:
            cursor.execute("""
                UPDATE applications SET
                    username = COALESCE(?, username),
                    user_name = ?,
                    has_contraindications = ?,
                    contraindications_flag = ?,
                    contraindications_list = ?,
                    voice_tag = ?,
                    care_answer = ?,
                    client_age = ?,
                    client_city = ?,
                    client_contact = ?,
                    answers_json = ?,
                    analysis_text = ?,
                    voice_reply = COALESCE(?, voice_reply),
                    updated_at = ?
                WHERE id = ?
            """, (
                username, user_name, contra_int, contraindications_flag,
                contraindications_list, voice_tag, care_answer,
                client_age, client_city, client_contact,
                answers_json, analysis_text, voice_reply, now,
                existing_application_id
            ))
            application_id = existing_application_id
        else:
            cursor.execute("""
                INSERT INTO applications (
                    user_id, username, user_name,
                    has_contraindications, contraindications_flag, contraindications_list,
                    voice_tag, care_answer, client_age, client_city, client_contact,
                    answers_json, analysis_text, voice_reply, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                user_id, username, user_name,
                contra_int, contraindications_flag, contraindications_list,
                voice_tag, care_answer, client_age, client_city, client_contact,
                answers_json, analysis_text, voice_reply, now, now
            ))
            application_id = cursor.lastrowid

        cursor.execute("""
            INSERT INTO users (
                user_id, username, user_name, survey_completed,
                application_id, has_contraindications, contraindications_flag,
                voice_tag, client_age, client_city, client_contact, voice_reply, payment_status,
                tags, care_answer, medical_note, allergy_note,
                answers_json, analysis_text, created_at, updated_at
            )
            VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                user_name = excluded.user_name,
                survey_completed = 1,
                application_id = excluded.application_id,
                has_contraindications = excluded.has_contraindications,
                contraindications_flag = excluded.contraindications_flag,
                voice_tag = excluded.voice_tag,
                client_age = excluded.client_age,
                client_city = excluded.client_city,
                client_contact = excluded.client_contact,
                voice_reply = COALESCE(excluded.voice_reply, users.voice_reply),
                payment_status = NULL,
                tags = excluded.tags,
                care_answer = excluded.care_answer,
                medical_note = excluded.medical_note,
                allergy_note = excluded.allergy_note,
                answers_json = excluded.answers_json,
                analysis_text = excluded.analysis_text,
                updated_at = excluded.updated_at
        """, (
            user_id, username, user_name,
            application_id, contra_int, contraindications_flag,
            voice_tag, client_age, client_city, client_contact, voice_reply,
            tags_json, care_answer, medical_note, allergy_note,
            answers_json, analysis_text, now, now
        ))
        conn.commit()
    return application_id


def update_application_voice_reply(application_id: int, user_id: int, voice_reply: str):
    """Сохраняет ответ клиента на финальный вопрос из голосового сообщения."""
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        if application_id:
            cursor.execute(
                "UPDATE applications SET voice_reply = ?, updated_at = ? WHERE id = ?",
                (voice_reply, now, application_id)
            )
        cursor.execute(
            "UPDATE users SET voice_reply = ?, updated_at = ? WHERE user_id = ?",
            (voice_reply, now, user_id)
        )
        conn.commit()


def update_application_payment_status(application_id: Optional[int], user_id: int, payment_status: str):
    """Сохраняет готовность клиента оплатить стартовый разбор (1 500 ₽)."""
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        if application_id:
            cursor.execute(
                "UPDATE applications SET payment_status = ?, updated_at = ? WHERE id = ?",
                (payment_status, now, application_id)
            )
        cursor.execute(
            "UPDATE users SET payment_status = ?, updated_at = ? WHERE user_id = ?",
            (payment_status, now, user_id)
        )
        conn.commit()


def get_application(application_id: int) -> Optional[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM applications WHERE id = ?", (application_id,))
        row = cursor.fetchone()
        return dict(row) if row else None


def get_all_applications() -> List[Dict[str, Any]]:
    """Возвращает все заявки для экспорта в таблицу."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM applications ORDER BY id DESC")
        return [dict(row) for row in cursor.fetchall()]


def get_unpaid_applications(limit: int = 15) -> List[Dict[str, Any]]:
    """Возвращает последние заявки, по которым бронь ещё не подтверждена."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM applications
            WHERE COALESCE(payment_status, '') != 'PAID_CONFIRMED'
            ORDER BY id DESC
            LIMIT ?
        """, (limit,))
        return [dict(row) for row in cursor.fetchall()]


def find_application_by_target(target: str) -> Optional[Dict[str, Any]]:
    """Ищет заявку по номеру (13), Telegram ID (441638294) или @username."""
    clean = (target or "").strip()
    if not clean:
        return None
    with get_connection() as conn:
        cursor = conn.cursor()
        if clean.isdigit():
            val = int(clean)
            cursor.execute("SELECT * FROM applications WHERE id = ?", (val,))
            row = cursor.fetchone()
            if row:
                return dict(row)
            cursor.execute(
                "SELECT * FROM applications WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (val,)
            )
            row = cursor.fetchone()
            if row:
                return dict(row)
            return None

        uname = clean.lstrip("@").lower()
        cursor.execute(
            "SELECT * FROM applications WHERE LOWER(COALESCE(username, '')) = ? ORDER BY id DESC LIMIT 1",
            (uname,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None


def set_user_thread_id(user_id: int, thread_id: int):
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE users SET thread_id = ?, updated_at = ? WHERE user_id = ?
        """, (thread_id, now, user_id))
        conn.commit()


def is_survey_completed(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user.get("survey_completed") == 1)


def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = cursor.fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (key, str(value)))
        conn.commit()


# ================== АКТИВНЫЕ ДИАЛОГИ И МАРШРУТИЗАЦИЯ ==================

def save_message_routing(operator_msg_id: int, operator_id: int, client_id: int):
    """Сохраняет соответствие сообщения у оператора и ID клиента (для ответа через Reply)."""
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO message_routing (operator_msg_id, operator_id, client_id, created_at)
            VALUES (?, ?, ?, ?)
        """, (operator_msg_id, operator_id, client_id, now))
        conn.commit()


def get_client_by_operator_msg_id(operator_msg_id: int, operator_id: Optional[int] = None) -> Optional[int]:
    """Находит client_id по ID сообщения в чате оператора."""
    with get_connection() as conn:
        cursor = conn.cursor()
        if operator_id:
            cursor.execute(
                "SELECT client_id FROM message_routing WHERE operator_msg_id = ? AND operator_id = ?",
                (operator_msg_id, operator_id)
            )
        else:
            cursor.execute(
                "SELECT client_id FROM message_routing WHERE operator_msg_id = ?",
                (operator_msg_id,)
            )
        row = cursor.fetchone()
        return row["client_id"] if row else None


def set_active_dialog(operator_id: int, client_id: int, window_msg_id: Optional[int] = None):
    """Активирует диалог с клиентом и переключает фокус оператора на него."""
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE active_dialogs SET is_focused = 0 WHERE operator_id = ?", (operator_id,))
        if window_msg_id is not None:
            cursor.execute("""
                INSERT INTO active_dialogs (operator_id, client_id, is_focused, window_msg_id, started_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(operator_id, client_id) DO UPDATE SET is_focused = 1, window_msg_id = excluded.window_msg_id
            """, (operator_id, client_id, window_msg_id, now))
        else:
            cursor.execute("""
                INSERT INTO active_dialogs (operator_id, client_id, is_focused, started_at)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(operator_id, client_id) DO UPDATE SET is_focused = 1
            """, (operator_id, client_id, now))
        conn.commit()


def set_dialog_window_msg_id(operator_id: int, client_id: int, window_msg_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE active_dialogs SET window_msg_id = ?
            WHERE operator_id = ? AND client_id = ?
        """, (window_msg_id, operator_id, client_id))
        conn.commit()


def get_dialog_window_msg_id(operator_id: int, client_id: int) -> Optional[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT window_msg_id FROM active_dialogs
            WHERE operator_id = ? AND client_id = ?
        """, (operator_id, client_id))
        row = cursor.fetchone()
        return row["window_msg_id"] if row and row["window_msg_id"] else None


def get_active_dialog_for_operator(operator_id: int) -> Optional[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT client_id FROM active_dialogs WHERE operator_id = ? AND is_focused = 1",
            (operator_id,)
        )
        row = cursor.fetchone()
        return row["client_id"] if row else None


def leave_current_chat(operator_id: int) -> Optional[int]:
    focused = get_active_dialog_for_operator(operator_id)
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE active_dialogs SET is_focused = 0 WHERE operator_id = ?", (operator_id,))
        conn.commit()
    return focused


def get_open_dialogs_for_operator(operator_id: int) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT a.client_id, a.is_focused, a.started_at, u.user_name, u.username
            FROM active_dialogs a
            LEFT JOIN users u ON a.client_id = u.user_id
            WHERE a.operator_id = ?
            ORDER BY a.is_focused DESC, a.started_at DESC
        """, (operator_id,))
        return [dict(row) for row in cursor.fetchall()]


def get_active_dialog_for_client(client_id: int) -> Optional[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT operator_id FROM active_dialogs WHERE client_id = ? ORDER BY is_focused DESC LIMIT 1",
            (client_id,)
        )
        row = cursor.fetchone()
        return row["operator_id"] if row else None


def switch_operator_focus(operator_id: int, client_id: int):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE active_dialogs SET is_focused = 0 WHERE operator_id = ?", (operator_id,))
        cursor.execute(
            "UPDATE active_dialogs SET is_focused = 1 WHERE operator_id = ? AND client_id = ?",
            (operator_id, client_id)
        )
        conn.commit()


def close_active_dialog_for_operator(operator_id: int, client_id: Optional[int] = None) -> Optional[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        if not client_id:
            client_id = get_active_dialog_for_operator(operator_id)

        if client_id:
            cursor.execute(
                "DELETE FROM active_dialogs WHERE operator_id = ? AND client_id = ?",
                (operator_id, client_id)
            )
            cursor.execute(
                "SELECT client_id FROM active_dialogs WHERE operator_id = ? ORDER BY started_at DESC LIMIT 1",
                (operator_id,)
            )
            next_row = cursor.fetchone()
            if next_row:
                cursor.execute(
                    "UPDATE active_dialogs SET is_focused = 1 WHERE operator_id = ? AND client_id = ?",
                    (operator_id, next_row["client_id"])
                )
            conn.commit()
            return client_id
    return None


def close_all_dialogs_for_operator(operator_id: int) -> List[int]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT client_id FROM active_dialogs WHERE operator_id = ?", (operator_id,))
        clients = [row["client_id"] for row in cursor.fetchall()]
        cursor.execute("DELETE FROM active_dialogs WHERE operator_id = ?", (operator_id,))
        conn.commit()
        return clients


def close_active_dialog_for_client(client_id: int) -> Optional[int]:
    operator_id = get_active_dialog_for_client(client_id)
    if operator_id:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM active_dialogs WHERE client_id = ?", (client_id,))
            conn.commit()
    return operator_id


# ================== ИСТОРИЯ ЧАТА ==================

def save_chat_message(
    client_id: int,
    sender_type: str,
    sender_id: int,
    text: str,
    media_type: str = "text"
):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO chat_history (client_id, sender_type, sender_id, text, media_type, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (client_id, sender_type, sender_id, text, media_type, now))
        conn.commit()


def get_chat_history(client_id: int, limit: int = 20) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM (
                SELECT id, client_id, sender_type, sender_id, text, media_type, created_at
                FROM chat_history
                WHERE client_id = ?
                ORDER BY id DESC
                LIMIT ?
            ) ORDER BY id ASC
        """, (client_id, limit))
        return [dict(row) for row in cursor.fetchall()]


# ================== АНАЛИТИКА ВОРОНКИ (ОТВАЛЫ ПО ШАГАМ) ==================

def log_funnel_step(
    user_id: int,
    username: Optional[str],
    step_key: str,
    step_label: str = "",
    detail: str = "",
):
    """Записывает прохождение шага воронки в таблицу funnel_events."""
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO funnel_events (user_id, username, step_key, step_label, detail, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (user_id, username, step_key, step_label, detail[:500] if detail else "", now))
        conn.commit()


def get_funnel_stats() -> Dict[str, Any]:
    """
    Возвращает статистику воронки:
    - unique_by_step: dict[step_key -> count уникальных пользователей]
    - stuck_counts: dict[step_key -> count пользователей, у кого это последний шаг]
    - total_users: всего уникальных пользователей в событиях
    """
    with get_connection() as conn:
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(DISTINCT user_id) AS cnt FROM funnel_events")
        total_row = cursor.fetchone()
        total_users = total_row["cnt"] if total_row else 0

        cursor.execute("""
            SELECT step_key, COUNT(DISTINCT user_id) AS cnt
            FROM funnel_events
            GROUP BY step_key
        """)
        unique_by_step = {row["step_key"]: row["cnt"] for row in cursor.fetchall()}

        # Последний шаг для каждого пользователя (исключаем вспомогательные события вроде back / validation_fail)
        cursor.execute("""
            SELECT f1.step_key, COUNT(*) AS cnt
            FROM funnel_events f1
            INNER JOIN (
                SELECT user_id, MAX(id) AS max_id
                FROM funnel_events
                WHERE step_key NOT IN ('back', 'validation_fail', 'pay_text_instead_of_btn', 'private_msg')
                GROUP BY user_id
            ) f2 ON f1.id = f2.max_id
            GROUP BY f1.step_key
            ORDER BY cnt DESC
        """)
        stuck_counts = {row["step_key"]: row["cnt"] for row in cursor.fetchall()}

    return {
        "total_users": total_users,
        "unique_by_step": unique_by_step,
        "stuck_counts": stuck_counts,
    }


# ================== ЧЕРНОВИК АНКЕТЫ (ПРОДОЛЖЕНИЕ ПОСЛЕ ПАУЗЫ) ==================

def save_survey_draft(user_id: int, draft: Dict[str, Any]):
    """Сохраняет текущий прогресс анкеты, чтобы клиентка могла продолжить после пуша или рестарта."""
    now = datetime.now().isoformat()
    draft_str = json.dumps(draft, ensure_ascii=False)
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO users (user_id, draft_json, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                draft_json = excluded.draft_json,
                updated_at = excluded.updated_at
        """, (user_id, draft_str, now, now))
        conn.commit()


def get_survey_draft(user_id: int) -> Optional[Dict[str, Any]]:
    user = get_user(user_id)
    raw = user.get("draft_json") if user else None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def clear_survey_draft(user_id: int):
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET draft_json = NULL, updated_at = ? WHERE user_id = ?", (now, user_id))
        conn.commit()


# ================== ОПЛАТЫ PRODAMUS ==================

def check_payment_exists(payment_id: str) -> bool:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT 1 FROM payments WHERE payment_id = ?", (payment_id,))
        return cursor.fetchone() is not None


def save_payment(payment_id: str, application_id: Optional[int], user_id: int, amount: int) -> bool:
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        try:
            cursor.execute(
                "INSERT INTO payments (payment_id, application_id, user_id, amount, created_at) VALUES (?, ?, ?, ?, ?)",
                (payment_id, application_id, user_id, amount, now)
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False


# ================== ПЛАНИРОВЩИК АВТОНАПОМИНАНИЙ ==================

def schedule_push(
    user_id: int,
    application_id: Optional[int],
    push_type: str,
    scheduled_at_iso: str,
    replace_pending: bool = True,
):
    now = datetime.now().isoformat()
    with get_connection() as conn:
        cursor = conn.cursor()
        if replace_pending:
            if application_id is not None:
                cursor.execute("""
                    UPDATE scheduled_pushes
                    SET status = 'cancelled'
                    WHERE user_id = ? AND application_id = ? AND push_type = ? AND status = 'pending'
                """, (user_id, application_id, push_type))
            else:
                cursor.execute("""
                    UPDATE scheduled_pushes
                    SET status = 'cancelled'
                    WHERE user_id = ? AND push_type = ? AND status = 'pending'
                """, (user_id, push_type))

        cursor.execute("""
            INSERT INTO scheduled_pushes (user_id, application_id, push_type, scheduled_at, status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
        """, (user_id, application_id, push_type, scheduled_at_iso, now))
        conn.commit()


def cancel_pushes(
    user_id: Optional[int] = None,
    application_id: Optional[int] = None,
    push_types: Optional[List[str]] = None,
):
    clauses = ["status = 'pending'"]
    params: List[Any] = []
    if user_id is not None:
        clauses.append("user_id = ?")
        params.append(user_id)
    if application_id is not None:
        clauses.append("application_id = ?")
        params.append(application_id)
    if push_types:
        placeholders = ",".join("?" for _ in push_types)
        clauses.append(f"push_type IN ({placeholders})")
        params.extend(push_types)

    sql = f"UPDATE scheduled_pushes SET status = 'cancelled' WHERE {' AND '.join(clauses)}"
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        conn.commit()


def get_due_pushes(now_iso: str) -> List[Dict[str, Any]]:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM scheduled_pushes
            WHERE status = 'pending' AND scheduled_at <= ?
            ORDER BY scheduled_at ASC, id ASC
        """, (now_iso,))
        return [dict(row) for row in cursor.fetchall()]


def mark_push_status(push_id: int, status: str):
    now = datetime.now().isoformat() if status == "sent" else None
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE scheduled_pushes SET status = ?, sent_at = COALESCE(?, sent_at) WHERE id = ?",
            (status, now, push_id)
        )
        conn.commit()


def reschedule_push(push_id: int, new_scheduled_at_iso: str):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE scheduled_pushes SET scheduled_at = ? WHERE id = ? AND status = 'pending'",
            (new_scheduled_at_iso, push_id)
        )
        conn.commit()


def count_sent_pushes(user_id: int, application_id: Optional[int], push_types: List[str]) -> int:
    placeholders = ",".join("?" for _ in push_types)
    with get_connection() as conn:
        cursor = conn.cursor()
        if application_id is not None:
            cursor.execute(
                f"SELECT COUNT(*) AS cnt FROM scheduled_pushes WHERE user_id = ? AND application_id = ? AND push_type IN ({placeholders}) AND status = 'sent'",
                [user_id, application_id, *push_types]
            )
        else:
            cursor.execute(
                f"SELECT COUNT(*) AS cnt FROM scheduled_pushes WHERE user_id = ? AND push_type IN ({placeholders}) AND status = 'sent'",
                [user_id, *push_types]
            )
        row = cursor.fetchone()
        return row["cnt"] if row else 0