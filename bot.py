"""Telegram storefront and salon intake for Space of Beauty by Gromova."""
import html
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import telebot
from telebot import types

TOKEN = os.getenv("TOKEN", "").strip()
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID", "").strip()
if not TOKEN or not ADMIN_CHAT_ID:
    raise RuntimeError("Set TOKEN and ADMIN_CHAT_ID in Render")
ADMIN_CHAT_ID = int(ADMIN_CHAT_ID)
ADMIN_LINK = "https://t.me/beautyspace_admin"
bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=False)
BOT_DISPLAY_NAME = "Space of Beauty by Gromova | Прайс • Запис • Вільні вікна"
BOT_DESCRIPTION = "Послуги • актуальний прайс • вільні вікна • запис • зв’язок з адміністратором"
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
with (BASE_DIR / "eg_catalog.json").open(encoding="utf-8") as catalog_file:
    PRODUCT_DETAILS = json.load(catalog_file)
with (BASE_DIR / "salon_catalog.json").open(encoding="utf-8") as catalog_file:
    SALON_DETAILS = json.load(catalog_file)
PRODUCT_DETAILS.update(SALON_DETAILS)


# User analytics and mailing database.
# Primary storage is Neon Postgres via DATABASE_URL. SQLite is a local fallback only.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

if USE_POSTGRES:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError:
        import subprocess
        import sys
        subprocess.check_call([sys.executable, "-m", "pip", "install", "psycopg[binary]>=3.2,<4"])
        import psycopg
        from psycopg.rows import dict_row

DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
USER_DB_PATH = Path(os.getenv("USER_DB_PATH", str(DATA_DIR / "users.sqlite3")))
DB_LOCK = threading.Lock()
pending_broadcasts = {}

ENTRY_TERMS_LINK = '<a href="https://t.me/EG_by_gromova_shop_bot?start=terms">Умови</a>'
ENTRY_PROMPT_SCHEMA = """
    CREATE TABLE IF NOT EXISTS entry_prompts (
        chat_id BIGINT PRIMARY KEY,
        message_id BIGINT NOT NULL
    )
"""
ENTRY_TERMS_TEXT = (
    "<b>Умови користування ботом</b>\n\n"
    "Натискаючи «Увійти», ви погоджуєтеся на обробку технічних даних для роботи "
    "бота та ведення статистики відвідувань. Ви також погоджуєтеся отримувати в "
    "цьому чаті рекламні повідомлення про послуги салону та косметику EG BY GROMOVA.\n\n"
    "Якщо згодом ви захочете відписатися від розсилки, надішліть боту команду /unsubscribe."
)

PRIVACY_TEXT = (
    "<b>Конфіденційність</b>\n\n"
    "Під час взаємодії з ботом Telegram передає технічні дані, зокрема chat_id, "
    "ім'я та username, якщо він є. Бот може зберігати дату першого й останнього "
    "звернення та інформацію про те, які розділи відкривалися, щоб підтримувати "
    "роботу сервісу, бачити загальну статистику та розуміти інтерес до послуг "
    "салону, навчання й професійних матеріалів.\n\n"
    "Телефон та інші контактні дані зберігаються лише тоді, коли ви самі надсилаєте "
    "їх у заявці або замовленні. Дані не публікуються у відкритому доступі.\n\n"
    "За вашою згодою бот надсилає рекламні повідомлення про послуги салону та косметику "
    "EG BY GROMOVA. Якщо згодом ви захочете відписатися від розсилки, надішліть боту "
    "команду /unsubscribe.\n\n"
    "З питань щодо даних можна звернутися до адміністратора: " + ADMIN_LINK
)

EVENT_LABELS = {
    "start": "Запустили бот",
    "salon": "Салон",
    "training": "Навчання GRAY FUSION",
    "gray_channel": "Канал про сивину",
    "windows": "Вільні вікна",
    "price": "Прайс",
    "booking": "Запис / консультація",
    "shop": "Магазин",
    "pro_care": "Для салонів краси",
    "cart": "Кошик",
    "contact": "Адміністратор",
}


def sqlite_connect():
    conn = sqlite3.connect(str(USER_DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def pg_connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def init_user_db():
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        chat_id BIGINT PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        last_name TEXT,
                        first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        is_client BOOLEAN NOT NULL DEFAULT FALSE,
                        is_master BOOLEAN NOT NULL DEFAULT FALSE,
                        opted_out BOOLEAN NOT NULL DEFAULT FALSE,
                        blocked BOOLEAN NOT NULL DEFAULT FALSE,
                        interactions INTEGER NOT NULL DEFAULT 0,
                        consent_at TIMESTAMPTZ
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS events (
                        id BIGSERIAL PRIMARY KEY,
                        chat_id BIGINT NOT NULL REFERENCES users(chat_id) ON DELETE CASCADE,
                        event TEXT NOT NULL,
                        ts TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                conn.execute(ENTRY_PROMPT_SCHEMA)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_chat ON events(chat_id)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users(last_seen)")
                conn.execute("DELETE FROM events WHERE chat_id = %s", (ADMIN_CHAT_ID,))
                conn.execute("DELETE FROM users WHERE chat_id = %s", (ADMIN_CHAT_ID,))
        else:
            with sqlite_connect() as conn:
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS users (
                        chat_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        last_name TEXT,
                        first_seen TEXT NOT NULL,
                        last_seen TEXT NOT NULL,
                        is_client INTEGER NOT NULL DEFAULT 0,
                        is_master INTEGER NOT NULL DEFAULT 0,
                        opted_out INTEGER NOT NULL DEFAULT 0,
                        blocked INTEGER NOT NULL DEFAULT 0,
                        interactions INTEGER NOT NULL DEFAULT 0,
                        consent_at TEXT
                    );
                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id INTEGER NOT NULL,
                        event TEXT NOT NULL,
                        ts TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
                    CREATE INDEX IF NOT EXISTS idx_events_chat ON events(chat_id);
                """)
                conn.execute(ENTRY_PROMPT_SCHEMA)
                columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
                if "consent_at" not in columns:
                    conn.execute("ALTER TABLE users ADD COLUMN consent_at TEXT")
                conn.execute("DELETE FROM events WHERE chat_id = ?", (ADMIN_CHAT_ID,))
                conn.execute("DELETE FROM users WHERE chat_id = ?", (ADMIN_CHAT_ID,))


def now_dt():
    return datetime.now(ZoneInfo("Europe/Kyiv"))


def now_iso():
    return now_dt().isoformat(timespec="seconds")


def register_user(chat_id, user=None, event=None, client=False, master=False):
    if int(chat_id) == ADMIN_CHAT_ID:
        return
    username = getattr(user, "username", None) if user else None
    first_name = getattr(user, "first_name", None) if user else None
    last_name = getattr(user, "last_name", None) if user else None
    ts = now_dt()
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute(
                    """
                    INSERT INTO users (
                        chat_id, username, first_name, last_name, first_seen, last_seen,
                        is_client, is_master, blocked, interactions
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, FALSE, 1)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        username = COALESCE(EXCLUDED.username, users.username),
                        first_name = COALESCE(EXCLUDED.first_name, users.first_name),
                        last_name = COALESCE(EXCLUDED.last_name, users.last_name),
                        last_seen = EXCLUDED.last_seen,
                        is_client = users.is_client OR EXCLUDED.is_client,
                        is_master = users.is_master OR EXCLUDED.is_master,
                        blocked = FALSE,
                        interactions = users.interactions + 1
                    """,
                    (
                        int(chat_id), username, first_name, last_name, ts, ts,
                        bool(client), bool(master),
                    ),
                )
                if event:
                    conn.execute(
                        "INSERT INTO events (chat_id, event, ts) VALUES (%s, %s, %s)",
                        (int(chat_id), event, ts),
                    )
        else:
            iso = ts.isoformat(timespec="seconds")
            with sqlite_connect() as conn:
                conn.execute(
                    """
                    INSERT INTO users (
                        chat_id, username, first_name, last_name, first_seen, last_seen,
                        is_client, is_master, blocked, interactions
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        username = COALESCE(excluded.username, users.username),
                        first_name = COALESCE(excluded.first_name, users.first_name),
                        last_name = COALESCE(excluded.last_name, users.last_name),
                        last_seen = excluded.last_seen,
                        is_client = MAX(users.is_client, excluded.is_client),
                        is_master = MAX(users.is_master, excluded.is_master),
                        blocked = 0,
                        interactions = users.interactions + 1
                    """,
                    (
                        int(chat_id), username, first_name, last_name, iso, iso,
                        int(bool(client)), int(bool(master)),
                    ),
                )
                if event:
                    conn.execute(
                        "INSERT INTO events (chat_id, event, ts) VALUES (?, ?, ?)",
                        (int(chat_id), event, iso),
                    )


def track_message(message, event=None, client=False, master=False):
    if not message or message.chat.type != "private":
        return
    register_user(message.chat.id, message.from_user, event, client, master)


def track_callback(call, event=None, client=False, master=False):
    if not call or not call.message or call.message.chat.type != "private":
        return
    register_user(call.message.chat.id, call.from_user, event, client, master)


def set_consent(chat_id, *, current_terms=False):
    if int(chat_id) == ADMIN_CHAT_ID:
        return
    ts = now_dt()
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute(
                    "UPDATE users SET consent_at = COALESCE(consent_at, %s), last_seen = %s WHERE chat_id = %s",
                    (ts, ts, int(chat_id)),
                )
                if current_terms:
                    conn.execute(
                        "INSERT INTO events (chat_id, event, ts) VALUES (%s, %s, %s)",
                        (int(chat_id), "entry_terms_v1", ts),
                    )
        else:
            iso = ts.isoformat(timespec="seconds")
            with sqlite_connect() as conn:
                conn.execute(
                    "UPDATE users SET consent_at = COALESCE(consent_at, ?), last_seen = ? WHERE chat_id = ?",
                    (iso, iso, int(chat_id)),
                )
                if current_terms:
                    conn.execute(
                        "INSERT INTO events (chat_id, event, ts) VALUES (?, ?, ?)",
                        (int(chat_id), "entry_terms_v1", iso),
                    )


def has_consent(chat_id):
    if int(chat_id) == ADMIN_CHAT_ID:
        return True
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                row = conn.execute(
                    "SELECT consent_at FROM users WHERE chat_id = %s",
                    (int(chat_id),),
                ).fetchone()
        else:
            with sqlite_connect() as conn:
                row = conn.execute(
                    "SELECT consent_at FROM users WHERE chat_id = ?",
                    (int(chat_id),),
                ).fetchone()
    return bool(row and row["consent_at"])


def remove_entry_buttons(chat_id, message_id):
    try:
        bot.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
    except telebot.apihelper.ApiTelegramException as exc:
        description = exc.description.lower()
        if exc.error_code != 400 or not any(reason in description for reason in (
            "message is not modified", "message to edit not found", "message can't be edited"
        )):
            raise


def send_entry_prompt(chat_id):
    actions = types.InlineKeyboardMarkup()
    actions.add(types.InlineKeyboardButton("Увійти", callback_data="enter:v1"))
    connect = pg_connect if USE_POSTGRES else sqlite_connect
    param = "%s" if USE_POSTGRES else "?"
    with connect() as conn:
        if USE_POSTGRES:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (int(chat_id),))
        else:
            conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            f"SELECT message_id FROM entry_prompts WHERE chat_id = {param}", (chat_id,)
        ).fetchone()
        if previous:
            remove_entry_buttons(chat_id, previous["message_id"])
        prompt = bot.send_message(chat_id, "Бажаєте увійти до бота?", reply_markup=actions)
        conn.execute(
            f"INSERT INTO entry_prompts (chat_id, message_id) VALUES ({param}, {param}) "
            "ON CONFLICT (chat_id) DO UPDATE SET message_id = excluded.message_id",
            (chat_id, prompt.message_id),
        )
    bot.send_message(chat_id, ENTRY_TERMS_LINK, disable_web_page_preview=True)


def set_role(chat_id, role):
    if role not in ("client", "master"):
        return
    ts = now_dt()
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                if role == "client":
                    conn.execute(
                        "UPDATE users SET is_client = TRUE, last_seen = %s WHERE chat_id = %s",
                        (ts, int(chat_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET is_master = TRUE, last_seen = %s WHERE chat_id = %s",
                        (ts, int(chat_id)),
                    )
        else:
            iso = ts.isoformat(timespec="seconds")
            with sqlite_connect() as conn:
                if role == "client":
                    conn.execute(
                        "UPDATE users SET is_client = 1, last_seen = ? WHERE chat_id = ?",
                        (iso, int(chat_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET is_master = 1, last_seen = ? WHERE chat_id = ?",
                        (iso, int(chat_id)),
                    )


def user_has_segment(chat_id):
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                row = conn.execute(
                    "SELECT is_client, is_master FROM users WHERE chat_id = %s",
                    (int(chat_id),),
                ).fetchone()
        else:
            with sqlite_connect() as conn:
                row = conn.execute(
                    "SELECT is_client, is_master FROM users WHERE chat_id = ?",
                    (int(chat_id),),
                ).fetchone()
    return bool(row and (row["is_client"] or row["is_master"]))


def set_opt_out(chat_id, opted_out):
    ts = now_dt()
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute(
                    "UPDATE users SET opted_out = %s, last_seen = %s WHERE chat_id = %s",
                    (bool(opted_out), ts, int(chat_id)),
                )
        else:
            iso = ts.isoformat(timespec="seconds")
            with sqlite_connect() as conn:
                conn.execute(
                    "UPDATE users SET opted_out = ?, last_seen = ? WHERE chat_id = ?",
                    (int(bool(opted_out)), iso, int(chat_id)),
                )


def mark_blocked(chat_id):
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute("UPDATE users SET blocked = TRUE WHERE chat_id = %s", (int(chat_id),))
        else:
            with sqlite_connect() as conn:
                conn.execute("UPDATE users SET blocked = 1 WHERE chat_id = ?", (int(chat_id),))


def recipient_rows(segment):
    filters_pg = ["opted_out = FALSE", "blocked = FALSE", "consent_at IS NOT NULL"]
    filters_sq = ["opted_out = 0", "blocked = 0", "consent_at IS NOT NULL"]
    if segment == "clients":
        filters_pg.append("is_client = TRUE")
        filters_sq.append("is_client = 1")
    elif segment == "masters":
        filters_pg.append("is_master = TRUE")
        filters_sq.append("is_master = 1")
    elif segment == "both":
        filters_pg.extend(["is_client = TRUE", "is_master = TRUE"])
        filters_sq.extend(["is_client = 1", "is_master = 1"])
    elif segment != "all":
        return []
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                return conn.execute(
                    "SELECT chat_id FROM users WHERE " + " AND ".join(filters_pg) + " ORDER BY chat_id"
                ).fetchall()
        with sqlite_connect() as conn:
            return conn.execute(
                "SELECT chat_id FROM users WHERE " + " AND ".join(filters_sq) + " ORDER BY chat_id"
            ).fetchall()


def stats_text():
    now = now_dt()
    week = now - timedelta(days=7)
    month = now - timedelta(days=30)
    today = now.date()
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        COUNT(*) FILTER (WHERE is_client) AS clients,
                        COUNT(*) FILTER (WHERE is_master) AS masters,
                        COUNT(*) FILTER (WHERE is_client AND is_master) AS both_roles,
                        COUNT(*) FILTER (WHERE NOT is_client AND NOT is_master) AS unknown_role,
                        COUNT(*) FILTER (WHERE opted_out) AS opted_out,
                        COUNT(*) FILTER (WHERE blocked) AS blocked,
                        COUNT(*) FILTER (WHERE last_seen >= %s) AS active_7,
                        COUNT(*) FILTER (WHERE last_seen >= %s) AS active_30,
                        COUNT(*) FILTER (WHERE first_seen::date = %s) AS new_today,
                        COUNT(*) FILTER (WHERE first_seen >= %s) AS new_7
                    FROM users
                    WHERE consent_at IS NOT NULL
                    """,
                    (week, month, today, week),
                ).fetchone()
                top = conn.execute(
                    """
                    SELECT event, COUNT(*) AS qty
                    FROM events
                    WHERE ts >= %s
                    GROUP BY event
                    ORDER BY qty DESC
                    LIMIT 8
                    """,
                    (month,),
                ).fetchall()
        else:
            week_s = week.isoformat(timespec="seconds")
            month_s = month.isoformat(timespec="seconds")
            with sqlite_connect() as conn:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN is_client = 1 THEN 1 ELSE 0 END) AS clients,
                        SUM(CASE WHEN is_master = 1 THEN 1 ELSE 0 END) AS masters,
                        SUM(CASE WHEN is_client = 1 AND is_master = 1 THEN 1 ELSE 0 END) AS both_roles,
                        SUM(CASE WHEN is_client = 0 AND is_master = 0 THEN 1 ELSE 0 END) AS unknown_role,
                        SUM(CASE WHEN opted_out = 1 THEN 1 ELSE 0 END) AS opted_out,
                        SUM(CASE WHEN blocked = 1 THEN 1 ELSE 0 END) AS blocked,
                        SUM(CASE WHEN last_seen >= ? THEN 1 ELSE 0 END) AS active_7,
                        SUM(CASE WHEN last_seen >= ? THEN 1 ELSE 0 END) AS active_30,
                        SUM(CASE WHEN substr(first_seen, 1, 10) = ? THEN 1 ELSE 0 END) AS new_today,
                        SUM(CASE WHEN first_seen >= ? THEN 1 ELSE 0 END) AS new_7
                    FROM users
                    WHERE consent_at IS NOT NULL
                    """,
                    (week_s, month_s, today.isoformat(), week_s),
                ).fetchone()
                top = conn.execute(
                    """
                    SELECT event, COUNT(*) AS qty
                    FROM events
                    WHERE ts >= ?
                    GROUP BY event
                    ORDER BY qty DESC
                    LIMIT 8
                    """,
                    (month_s,),
                ).fetchall()
    lines = [
        "<b>Статистика Telegram-бота</b>",
        "",
        f"Усього користувачів: <b>{row['total'] or 0}</b>",
        f"Клієнти / інтерес до салону: <b>{row['clients'] or 0}</b>",
        f"Майстри / інтерес до навчання: <b>{row['masters'] or 0}</b>",
        f"І клієнти, і майстри: <b>{row['both_roles'] or 0}</b>",
        f"Ще не визначені: <b>{row['unknown_role'] or 0}</b>",
        "",
        f"Нові сьогодні: <b>{row['new_today'] or 0}</b>",
        f"Нові за 7 днів: <b>{row['new_7'] or 0}</b>",
        f"Активні за 7 днів: <b>{row['active_7'] or 0}</b>",
        f"Активні за 30 днів: <b>{row['active_30'] or 0}</b>",
        f"Відмовилися від розсилок: <b>{row['opted_out'] or 0}</b>",
        f"Заблокували бот: <b>{row['blocked'] or 0}</b>",
    ]
    if top:
        lines.extend(["", "<b>Що відкривали за 30 днів:</b>"])
        for item in top:
            label = EVENT_LABELS.get(item["event"], item["event"])
            lines.append(f"• {html.escape(label)} — {item['qty']}")
    return "\n".join(lines)


def broadcast_worker(admin_chat_id, segment, body, photo_file_id=None):
    rows = recipient_rows(segment)
    sent = failed = blocked = 0
    message = html.escape(body) + "\n\nЩоб не отримувати розсилки від бота: /unsubscribe"
    for row in rows:
        chat_id = int(row["chat_id"])
        try:
            if photo_file_id:
                # Telegram photo captions are limited to 1024 characters.
                # Send the original photo and complete text as consecutive messages.
                bot.send_photo(chat_id, photo_file_id)
            bot.send_message(chat_id, message, disable_web_page_preview=True)
            sent += 1
        except Exception as exc:
            failed += 1
            code = getattr(exc, "error_code", None)
            lowered = str(exc).lower()
            if code == 403 or "blocked" in lowered or "forbidden" in lowered:
                mark_blocked(chat_id)
                blocked += 1
        time.sleep(0.05)
    bot.send_message(
        admin_chat_id,
        "<b>Розсилка завершена</b>\n"
        f"Надіслано: {sent}\n"
        f"Не доставлено: {failed}\n"
        f"Заблокували бот: {blocked}",
    )


init_user_db()

HOME = "🏠 Головне меню"
BACK = "⬅️ Назад"
SALON = "Салон"
SHOP = "Магазин косметики"
CART = "🧺 Кошик"
CONTACT = "Зв'язатися з адміністратором"
PRICE = "Прайс салону"
TEAM = "👥 Наша команда"
SALON_INTRO = "🏡 Знайомство з салоном"
MAP_MENU = "📍 Як нас знайти"
WINDOWS = "Найближчі вільні вікна"
HAIRCUT = "Стрижка"
BOOK = "📝 Консультація / запис"
HOME_CARE = "Домашній догляд"
COLOR_BOX = "Color Box"
TRAINING = "🎓 Навчання для майстрів"
GRAY_CHANNEL = "GRAY FUSION | Все про сивину"
GRAY_CHANNEL_URL = "https://t.me/gromova_sedina_kiev"
PRO_CARE = "Для салонів краси"
CLEAR = "Очистити кошик"
CHECKOUT = "✅ Оформити замовлення"
CANCEL = "Скасувати"
REMOVE = "Прибрати товар"

# Only a confirmed price is shown. The administrator confirms all other
# prices, volumes and stock before taking payment.
PRODUCTS = {
    "Шампунь EG №1 Очищення, 400 мл": 1200,
    "Шампунь EG №2 Баланс, 400 мл": 1200,
    "Зволожувальний бальзам EG, 250 мл": 1200,
    "Кондиціонер EG, 400 мл": 1200,
    "Відновлювальний спрей EG, 250 мл": 1200,
    "Термозахист EG, 100 мл": 1200,
    "Маска EG Step 1 — ліпідна, 250 мл": 1200,
    "Маска EG Step 2 — амінокератинова, 250 мл": 1200,
    "Маска EG Step 3 — протеїнова, 250 мл": 1200,
    "Тонуюча маска by Gromova, 250 мл": 1000,
    "Color Box для прикореневої зони, 60 мл": 1800,
    "Color Box для довжини": 3500,
}
for name, details in SALON_DETAILS.items():
    PRODUCTS[name] = details.get("price", PRODUCTS.get(name))
HOME_PRODUCTS = [
    "Маска EG Step 1 — ліпідна, 250 мл",
    "Маска EG Step 2 — амінокератинова, 250 мл",
    "Маска EG Step 3 — протеїнова, 250 мл",
    "Зволожувальний бальзам EG, 250 мл",
    "Відновлювальний спрей EG, 250 мл",
    "Шампунь EG №1 Очищення, 400 мл",
    "Шампунь EG №2 Баланс, 400 мл",
    "Кондиціонер EG, 400 мл",
    "Термозахист EG, 100 мл",
]
CATEGORIES = {
    HOME_CARE: HOME_PRODUCTS,
    COLOR_BOX: [name for name in PRODUCTS if name.startswith("Color Box")],
    PRO_CARE: list(SALON_DETAILS),
}

product_category = {name: category for category, names in CATEGORIES.items() for name in names}
SERVICES = {
    "GRAY FUSION — робота із сивиною":
        "GRAY FUSION — фарбування за природним малюнком сивини\n\nМи повторюємо розташування вашої сивини по довжині, поєднуючи світлі та темні пасма. Кількість світлого підбираємо відповідно до кількості сивини, а натуральний корінь не фарбуємо. Завдяки цьому колір плавно відростає без різкої межі, і вам не потрібно зафарбовувати корені кожні 3–4 тижні.\n\nРобота займає приблизно 6–10 годин.\n\nОрієнтовна вартість:\n• 1 довжина — 11 000–12 000 грн\n• 2 довжина — 13 000–14 000 грн\n• 3 довжина — 15 000–16 000 грн\n• 4 довжина — 16 000–17 000 грн\n\nЯкщо волосся раніше фарбували в темний колір, попередньо потрібна змивка. Її виконуємо в окремий день, тому на таку роботу потрібно виділити два дні. Вартість змивки розраховується додатково.\n\nПеред записом обов’язкова консультація з адміністратором, щоб уточнити вартість і спланувати візити з урахуванням вашої довжини, густоти та попередніх фарбувань.\n\nПісля GRAY FUSION потрібно приходити на контроль кольору та догляд раз на 3–4 місяці, максимум через 4,5 місяця. На цих візитах ми оцінюємо стан волосся й за потреби освіжаємо відтінок.",
    "Камуфляж сивини":
        "Камуфляж сивини\n\nПоверхневе тонування сивини у прикореневій зоні. Залежно від бажаного результату можна надати сивині теплішого відтінку без затемнення або злегка «припилити» її на 1–2 тони.\n\nКамуфляж виконується лише на прикореневій зоні до 3 см.\n\nЯкщо у вас повністю натуральне волосся, перед процедурою потрібна консультація з майстром, щоб визначити, чи підходить вам камуфляж і який результат можна отримати.\n\nВартість — 3000 грн за прикореневу зону до 3 см.",
    "Тонування волосся":
        "Тонування волосся\n\nВиконуємо тонування кислим барвником Redken.\n\nВартість — 3000–4000 грн.\nТривалість — 2,5–3 години.\n\nЯкщо додатково потрібна нейтралізація небажаного відтінку або вирівнювання кольору, доплата становить 500–1000 грн.\n\nПеред записом потрібна консультація з адміністратором або майстром, щоб уточнити необхідні етапи роботи та остаточну вартість.",
    "Реконструкція 8D by Gromova":
        "Реконструкція 8D by Gromova\n\nПоетапний салонний догляд для сухого, пористого, освітленого та пошкодженого волосся. Допомагає зменшити жорсткість і сплутування, повернути м’якість, еластичність, гладкість та блиск.\n\nЩо означає «наповнити волосся»?\nПісля освітлення або частих фарбувань волосся може відчуватися сухим, шорстким і «порожнім». Під час процедури ми послідовно працюємо з ліпідним доглядом, амінокислотами, протеїнами та зволоженням. Волосся стає більш щільним і пружним на дотик, краще ковзає та легше розчісується.\n\nП’ять етапів догляду:\n1. Ліпіди й цераміди — пом’якшують пористі ділянки, згладжують поверхню та зменшують тертя.\n2. Амінокислотний спрей — зволожує й готує волосся до наступного протеїнового етапу.\n3. Кератин і протеїни — додають відчуття щільності та пружності, покращують стан пошкодженої поверхні.\n4. Інтенсивне зволоження — допомагає утримувати вологу, підтримує гнучкість і зменшує пухнастість.\n5. Фінальне розгладжування — надає блиск, полегшує розчісування та завершує догляд.\n\nМайстер оцінює стан волосся перед процедурою. Результат і його тривалість залежать від початкового пошкодження та домашнього догляду.\n\nТривалість:\n• Окрема реконструкція — до 2 годин.\n• Разом із тонуванням — приблизно 2–2,5 години, іноді до 3 годин.\n\nВартість окремої реконструкції:\n• 1 довжина — 3000 грн\n• 2 довжина — 3500 грн\n• 3 довжина — 4000 грн\n• 4 довжина — 4500 грн\n• 5 довжина — 5000 грн\n\nТонування оплачується додатково. Вашу категорію довжини та загальну вартість комплексу уточнить адміністратор перед записом.",
    "Вихід із темного / чорного":
        "Вихід із темного / чорного\n\nДля волосся, раніше пофарбованого в темний або чорний колір. Працюємо з накопиченим штучним пігментом, щоб перейти до світлішого відтінку або виконати обрану техніку фарбування.\n\nРоботу розділяємо на два дні.\n\nПерший день — приблизно 4–5 годин.\nВиконуємо змивку косметичного пігменту, реконструкцію та попередню підготовку волосся до наступного етапу.\n\nДругий день — приблизно 6–10 годин.\nВиконуємо саме фарбування за узгодженим із майстром планом: необхідне освітлення, обрану техніку та тонування.\n\nНаскільки світлим може бути результат, залежить від стану волосся, попередніх фарбувань і накопиченого пігменту. Бажаний відтінок та можливості волосся обговорюємо з майстром до початку роботи.\n\nОрієнтовна вартість за два дні роботи:\n• 1 довжина — 15 000–16 000 грн\n• 2 довжина — 17 000–18 000 грн\n• 3 довжина — 21 000–22 000 грн\n• 4 довжина — 23 000–24 000 грн\n• 5 довжина — 25 000–26 000 грн\n\nПеред записом потрібна консультація. Остаточну вартість і план роботи майстер визначає після огляду волосся в салоні. Адміністратор допоможе записатися на консультацію та узгодити два дні для процедури.",
    "Розгладжування MODIFIX Dr. Sorbie":
        "Розгладжування MODIFIX Dr. Sorbie\n\nПроцедура для пористого, пухнастого та неслухняного волосся. Допомагає зменшити прояви надмірної пористості, зробити волосся більш гладким, слухняним і зручним в укладанні.\n\nЕфект м’якший, ніж після кератинового випрямлення: волосся зберігає об’єм, його можна накручувати. Вираженого ефекту повністю прямого волосся немає.\n\nПідходить для блонду, натурального, фарбованого й темного волосся. Особливо актуальна для пористого волосся після інтенсивних освітлень або виходу з чорного кольору. Перед процедурою майстер оцінює стан волосся та підбирає догляд.\n\nТривалість процедури — близько 3 годин.\nЕфект зберігається до 3 місяців залежно від стану волосся та домашнього догляду.\n\nВартість:\n• 1 довжина — 5000 грн\n• 2 довжина — 5500 грн\n• 3 довжина — 6000 грн\n• 4 довжина — 6500 грн\n• 5 довжина — 7000 грн\n\nВашу категорію довжини та вартість уточнимо перед записом.",
    HAIRCUT:
        "Стрижка жіноча — 1200 грн.\n"
        "Стрижка чоловіча — 1200 грн.\n"
        "Стрижка чубчика — 500 грн.\n\n"
        "Стрижка в Олени Громової — 1500 грн.\n"
        "Олена працює лише в комплексі з реконструкцією волосся. "
        "Реконструкція оплачується додатково й не входить у 1500 грн. "
        "Вартість реконструкції та загальну суму комплексу уточнить адміністратор перед записом.",
    "Інші послуги":
        "Інші послуги\n\nНаші майстри мають понад 10 років досвіду та володіють усіма техніками фарбування, зокрема:\n• AirTouch\n• Balayage\n• Шатуш\n• Мелірування\n• Однотонне фарбування\n\nЩоб підібрати техніку саме для вас, потрібна консультація. Розкажіть, який результат хочете отримати, — ми проконсультуємо щодо вашого випадку та зорієнтуємо у вартості.\n\nЗалиште заявку через кнопку «📝 Консультація / запис» або напишіть адміністратору: https://t.me/beautyspace_admin",
}
# Per-process state; an interrupted Render restart resets unfinished dialogs.
carts = {}
flows = {}
selection = {}
section = {}
ORDER_FIELDS = [
    ("first_name", "Ваше ім'я?"),
    ("last_name", "Ваше прізвище для Нової пошти?"),
    ("phone", "Номер телефону у форматі +380XXXXXXXXX?"),
    ("city", "Місто доставки?"),
    ("delivery", "Відділення чи поштомат Нової пошти?"),
    ("number", "Номер відділення або поштомату?"),
]
TEAM_BOOK_FIELDS = [
    ("service", "На яку послугу хочете записатися?"),
    ("when", "На яку дату або час вам було б зручно?"),
    ("name", "Як до вас звертатися?"),
    ("phone", "Залиште номер телефону у форматі +380XXXXXXXXX."),
]
BOOK_FIELDS = [
    ("name", "Як до вас звертатися?"),
    ("phone", "Залиште номер телефону у форматі +380XXXXXXXXX."),
    ("service", "Яка послуга вас цікавить? Можна коротко описати волосся і бажаний результат."),
    ("when", "Коли вам зручно прийти? Напишіть бажані дні або час."),
]

def keyboard(rows):
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    for row in rows:
        kb.row(*row)
    return kb

def menu(chat_id):
    section[chat_id] = "main"
    bot.send_message(chat_id, "Вітаємо у Space of Beauty by Gromova. Оберіть розділ:",
                     reply_markup=keyboard([[SALON, SHOP], [TRAINING], [GRAY_CHANNEL], [CART], [MAP_MENU], [CONTACT]]))


SALON_MAP_URL = (
    "https://www.google.com/maps/dir/?api=1"
    "&destination=%D0%9F%D1%80%D0%B8%D1%80%D1%96%D1%87%D0%BD%D0%B0+27%D0%95%2C+"
    "%D0%9A%D0%B8%D1%97%D0%B2%2C+%D0%A3%D0%BA%D1%80%D0%B0%D1%97%D0%BD%D0%B0"
)
SALON_INTRO_TEXT = (
    "<b>Знайомство зі Space of Beauty by Gromova 🤍</b>\n\n"
    "Ми знаходимося в Києві, на Оболоні, за адресою: вул. Прирічна, 27Е, "
    "просто біля набережної.\n\n"
    "У нас затишний, просторий салон із красивим краєвидом із вікон. "
    "Поки ми займаємося вашим волоссям, ви можете милуватися набережною "
    "та спостерігати за корабликами, що пропливають повз.\n\n"
    "Ми знаємо, що деякі процедури тривають 6–10 годин, тому подбали про "
    "те, щоб вам було комфортно протягом усього візиту.\n\n"
    "🚗 <b>Власна парковка</b>\n"
    "Приїжджайте на автомобілі. Біля салону є власна парковка для наших клієнтів.\n\n"
    "👘 <b>Турбота про ваш одяг</b>\n"
    "Кожному клієнту ми пропонуємо переодягнутися у спеціальний халат. "
    "Ваш одяг залишиться чистим, не забрудниться фарбою та не помнеться під час процедури.\n\n"
    "☕ <b>Чай, кава та смачна їжа</b>\n"
    "Ми завжди запропонуємо вам чай або каву. Якщо ви прийшли на тривале фарбування, "
    "можете замовити доставку їжі прямо до салону або попросити адміністратора "
    "допомогти із замовленням. Не соромтеся їсти під час перебування у нас!\n\n"
    "💻 <b>Працюйте, поки ми займаємося вашим волоссям</b>\n"
    "У салоні є Wi-Fi. Можете взяти ноутбук, працювати, відповідати на повідомлення "
    "та займатися своїми справами під час фарбування.\n\n"
    "⚡ <b>Ми готові до відключень світла та води</b>\n"
    "У салоні встановлений генератор, а також є запас води об'ємом 1000 літрів. "
    "Тому навіть під час відключень електроенергії ми можемо продовжувати роботу "
    "та виконувати заплановані процедури.\n\n"
    "У Space of Beauty by Gromova можна відпочивати, працювати, пити каву, "
    "обідати та просто насолоджуватися часом, поки ми займаємося вашим волоссям.\n\n"
    "Будемо раді бачити вас у нашому салоні! 🤍"
)


def show_salon_intro(chat_id):
    section[chat_id] = "salon_intro"
    image_path = BASE_DIR / "images/salon/salon-intro.jpg"
    if image_path.is_file():
        with image_path.open("rb") as photo:
            bot.send_photo(chat_id, photo, caption="Space of Beauty by Gromova 🤍")
    else:
        log.warning("Salon intro image not found: %s", image_path)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("📍 Як нас знайти", url=SALON_MAP_URL),
        types.InlineKeyboardButton("📝 Записатися", callback_data="salon_intro:book"),
    )
    markup.add(types.InlineKeyboardButton("🏠 Головне меню", callback_data="salon_intro:home"))
    bot.send_message(chat_id, SALON_INTRO_TEXT, reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data == "enter:terms")
def show_entry_terms(call):
    bot.answer_callback_query(call.id)
    if call.message and call.message.chat.type == "private":
        bot.send_message(call.message.chat.id, ENTRY_TERMS_TEXT)


@bot.callback_query_handler(func=lambda call: call.data in ("enter:yes", "enter:v1"))
def enter_bot(call):
    if not call.message or call.message.chat.type != "private":
        bot.answer_callback_query(call.id)
        return
    register_user(call.message.chat.id, call.from_user, event="start")
    set_consent(call.message.chat.id, current_terms=call.data == "enter:v1")
    bot.answer_callback_query(call.id, "Готово")
    menu(call.message.chat.id)


@bot.callback_query_handler(func=lambda call: bool(call.data and call.data.startswith("role:")))
def role_callback(call):
    if not call.message or call.message.chat.type != "private":
        bot.answer_callback_query(call.id)
        return
    role = call.data.partition(":")[2]
    if role not in ("client", "master"):
        bot.answer_callback_query(call.id)
        return
    track_callback(call, event="salon" if role == "client" else "training",
                   client=role == "client", master=role == "master")
    set_role(call.message.chat.id, role)
    bot.answer_callback_query(call.id, "Збережено")
    label = "клієнт салону" if role == "client" else "майстер / колорист"
    bot.send_message(call.message.chat.id, "Дякуємо. Позначили вас як " + label + ".")


@bot.callback_query_handler(func=lambda call: call.data == "salon_intro:home")
def salon_intro_home(call):
    if not call.message or call.message.chat.type != "private":
        bot.answer_callback_query(call.id)
        return
    bot.answer_callback_query(call.id)
    flows.pop(call.message.chat.id, None)
    menu(call.message.chat.id)


@bot.callback_query_handler(func=lambda call: call.data == "salon_intro:book")
def salon_intro_booking(call):
    if not call.message or call.message.chat.type != "private":
        bot.answer_callback_query(call.id)
        return
    track_callback(call, event="booking", client=True)
    bot.answer_callback_query(call.id)
    begin_flow(call.message.chat.id, "booking")


def salon(chat_id):
    section[chat_id] = "salon"
    bot.send_message(chat_id, "Салон на Оболоні, Київ, Прирічна 27Е. Що вас цікавить?",
                     reply_markup=keyboard([[SALON_INTRO], [PRICE], [WINDOWS], [BOOK], [TEAM], [CONTACT], [HOME]]))

# Staff-group messages are the source of truth for available times.
# The group's admin authorizes access using /bindwindows in that group.
# Never expose old hard-coded dates when the live source is missing.
from window_sync import parse as parse_group_windows

WINDOWS_SNAPSHOT_KEY = "gromova_windows_snapshot_v1"
WINDOWS_SOURCE_KEY = "gromova_windows_source_chat_id"


def _read_booking_setting(key):
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                row = conn.execute(
                    "SELECT value FROM booking_settings WHERE key = %s", (key,)
                ).fetchone()
        else:
            with sqlite_connect() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS booking_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                row = conn.execute(
                    "SELECT value FROM booking_settings WHERE key = ?", (key,)
                ).fetchone()
    return row["value"] if row else None


def _write_booking_setting(key, value):
    with DB_LOCK:
        if USE_POSTGRES:
            with pg_connect() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS booking_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute(
                    "INSERT INTO booking_settings (key, value) VALUES (%s, %s) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
        else:
            with sqlite_connect() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS booking_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                conn.execute(
                    "INSERT INTO booking_settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )


def _windows_snapshot():
    try:
        raw = _read_booking_setting(WINDOWS_SNAPSHOT_KEY)
        if not raw:
            return None
        data = json.loads(raw)
        if data.get("schema") != "gromova.windows.snapshot.v1":
            return None
        if not isinstance(data.get("services"), dict):
            return None
        return data
    except Exception:
        log.exception("Could not read the current windows snapshot")
        return None


def _windows_updated_label(snapshot):
    if not snapshot:
        return "Очікується підтвердження адміністратора"
    try:
        return datetime.fromisoformat(snapshot["updated_at"]).astimezone(
            ZoneInfo("Europe/Kyiv")
        ).strftime("%d.%m.%Y %H:%M")
    except (KeyError, TypeError, ValueError):
        return "Дата останньої перевірки невідома"


def _save_windows_message(message):
    """Ignore every group other than the explicitly bound staff source."""
    try:
        allowed = _read_booking_setting(WINDOWS_SOURCE_KEY)
        if allowed is None or str(message.chat.id) != allowed:
            return False
        parsed = parse_group_windows(message.text or "",
            datetime.fromtimestamp(message.edit_date or message.date, ZoneInfo("Europe/Kyiv")))
        if not parsed:
            return False
        service = parsed["service"]
        timestamp = int(message.edit_date or message.date)
        snapshot = _windows_snapshot() or {
            "schema": "gromova.windows.snapshot.v1",
            "services": {}, "pairs": [], "source_timestamps": {}, "source_message_ids": {}
        }
        times = snapshot.setdefault("source_timestamps", {})
        previous = int(times.get(service, 0))
        # Reordering or replaying old posts cannot restore stale slots.
        if timestamp < previous:
            return False
        if parsed["service"] == "вихід із темного":
            snapshot["pairs"] = parsed["pairs"]
        else:
            snapshot.setdefault("services", {})[service] = parsed["slots"]
        times[service] = timestamp
        snapshot.setdefault("source_message_ids", {})[service] = message.message_id
        snapshot["source"] = "Telegram group: Свободные окна для телеграмм бота"
        snapshot["updated_at"] = datetime.fromtimestamp(
            timestamp, ZoneInfo("Europe/Kyiv")).isoformat()
        _write_booking_setting(WINDOWS_SNAPSHOT_KEY,
            json.dumps(snapshot, ensure_ascii=False))
        log.info("Booking windows updated from authorized group: %s, %d slots/pairs",
                 service, len(parsed["slots"] or parsed["pairs"]))
        return True
    except Exception:
        log.exception("Rejected or failed booking-window group update")
        return False


@bot.message_handler(
    content_types=["text"],
    func=lambda message: (message.chat.type in ("group", "supergroup")
                          and bool(message.text)
                          and bool(message.text.strip())
                          and message.text.strip().split()[0].split("@")[0] == "/bindwindows")
)
def bind_windows_source(message):
    # Only the configured bot owner can grant a group authority over client windows.
    if not message.from_user or message.from_user.id != ADMIN_CHAT_ID:
        bot.reply_to(message, "Лише власник бота може підключити джерело вікон.")
        return
    try:
        _write_booking_setting(WINDOWS_SOURCE_KEY, str(message.chat.id))
        bot.reply_to(message,
            "Групу підключено. Нові повідомлення з датами оновлюватимуть вікна. "
            "Для автоматичного читання звичайних повідомлень додайте бота як адміністратора групи.")
    except Exception:
        log.exception("Could not bind booking group")
        bot.reply_to(message, "Не вдалося підключити групу. Перевірте базу даних.")


@bot.message_handler(
    content_types=["text"],
    func=lambda message: message.chat.type in ("group", "supergroup")
)
def source_group_message(message):
    _save_windows_message(message)


@bot.edited_message_handler(
    content_types=["text"],
    func=lambda message: message.chat.type in ("group", "supergroup")
)
def source_group_message_edited(message):
    _save_windows_message(message)


def window_date_label(day):
    months = ("січня", "лютого", "березня", "квітня", "травня", "червня",
              "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")
    return f"{day.day} {months[day.month - 1]}"


def available_windows(today=None):
    today = today or datetime.now(ZoneInfo("Europe/Kyiv")).date()
    state = _windows_snapshot()
    if state is None:
        return []
    last = today + timedelta(days=21)
    slots = {}

    def add(day, hour, service):
        if not today <= day <= last:
            return
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", hour):
            return
        choices = slots.setdefault((day, hour), [])
        if service not in choices:
            choices.append(service)

    for service, entries in state.get("services", {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, list) or len(entry) != 2:
                continue
            try:
                add(date.fromisoformat(entry[0]), entry[1], service)
            except (TypeError, ValueError):
