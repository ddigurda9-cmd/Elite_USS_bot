import asyncio
import html
import logging
import os
import sqlite3
import hashlib
import hmac
import json
import uuid
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
)
from aiohttp import web

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("elite_uss")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip().lstrip("@")
DB_PATH = os.getenv("DB_PATH", "elite_uss.db").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
WEBAPP_VERSION = "20261212-1"
ALLOW_DEMO_PAYMENTS = os.getenv("ALLOW_DEMO_PAYMENTS", "false").lower() == "true"

# Beta checkout test: this charges real Telegram Stars, but does not deliver an account.
BETA_COUNTRIES = {
    "usa": "США", "colombia": "Колумбия", "canada": "Канада",
    "indonesia": "Индонезия", "turkey": "Турция",
    "uk": "Соединённое Королевство", "brazil": "Бразилия",
    "bangladesh": "Бангладеш", "kazakhstan": "Казахстан",
    "poland": "Польша", "spain": "Испания", "philippines": "Филиппины",
    "india": "Индия", "germany": "Германия", "italy": "Италия",
    "thailand": "Таиланд", "argentina": "Аргентина", "mexico": "Мексика",
    "netherlands": "Нидерланды", "france": "Франция", "pakistan": "Пакистан",
    "vietnam": "Вьетнам", "australia": "Австралия",
}
BETA_STARS_PRICES = {
    "usa": 43, "colombia": 38, "canada": 40, "indonesia": 38,
    "turkey": 125, "uk": 80, "brazil": 80, "bangladesh": 34,
    "kazakhstan": 199, "poland": 199, "spain": 180, "philippines": 59,
    "india": 39, "germany": 179, "italy": 125, "thailand": 93,
    "argentina": 99, "mexico": 110, "netherlands": 140, "france": 167,
    "pakistan": 750, "vietnam": 290, "australia": 420,
}

# Demo products are intentionally non-purchasable by default.
PRODUCTS = {
    "eu_demo": {
        "title": "Telegram account (DEMO)",
        "stars": 1,
        "description": "Демонстрационная позиция. Покупка и передача аккаунта не активированы.",
        "demo": True,
    },
    "global_demo": {
        "title": "Telegram account (DEMO, Global)",
        "stars": 1,
        "description": "Демонстрационная позиция. Реальные аккаунты пока не подключены.",
        "demo": True,
    },
}


def db():
    if DB_PATH != ":memory:":
        Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                product_key TEXT NOT NULL,
                product_title TEXT NOT NULL,
                stars INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                activation_details TEXT,
                telegram_payment_charge_id TEXT,
                provider_payment_charge_id TEXT,
                created_at TEXT NOT NULL,
                refunded_at TEXT
            )
        """)
        # Safe additive migrations for databases created by earlier bot versions.
        columns = {row["name"] for row in con.execute("PRAGMA table_info(orders)")}
        additions = {
            "telegram_payment_charge_id": "TEXT",
            "provider_payment_charge_id": "TEXT",
            "refunded_at": "TEXT",
        }
        for name, sql_type in additions.items():
            if name not in columns:
                con.execute(f"ALTER TABLE orders ADD COLUMN {name} {sql_type}")

        con.execute("""
            CREATE TABLE IF NOT EXISTS beta_invoices (
                payload TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                country_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS support_tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                status TEXT NOT NULL DEFAULT 'open',
                assigned_admin_id INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS support_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_role TEXT NOT NULL,
                message_text TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS support_sessions (
                user_id INTEGER PRIMARY KEY,
                ticket_id INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                rating INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
                review_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                moderated_at TEXT
            )
        """)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def versioned_webapp_url():
    if not WEBAPP_URL.startswith("https://"):
        return ""
    parts = urlsplit(WEBAPP_URL)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["v"] = WEBAPP_VERSION
    return urlunsplit((parts.scheme, parts.netloc, parts.path or "/", urlencode(query), parts.fragment))


def main_menu():
    rows = []
    app_url = versioned_webapp_url()
    if app_url:
        rows.append([InlineKeyboardButton(
            text="✨ Открыть ELITE_USS",
            web_app=WebAppInfo(url=app_url),
        )])
    rows.extend([
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders")],
        [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def catalog_menu():
    rows = [
        [InlineKeyboardButton(
            text=f"{item['title']} — {item['stars']} ⭐",
            callback_data=f"buy:{key}",
        )]
        for key, item in PRODUCTS.items()
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def start(message: Message):
    await message.answer(
        "✨ <b>ELITE_USS</b>\nМагазин Telegram-аккаунтов. Выбери нужный раздел ниже.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


async def show_catalog(callback: CallbackQuery):
    await callback.message.edit_text(
        "🌍 <b>Каталог аккаунтов</b>\nПозиции пока демонстрационные; покупка и передача аккаунтов пока не включены.",
        reply_markup=catalog_menu(),
        parse_mode="HTML",
    )
    await callback.answer()


async def buy(callback: CallbackQuery, bot: Bot):
    key = callback.data.split(":", 1)[1]
    item = PRODUCTS.get(key)
    if not item:
        await callback.answer("Товар не найден.", show_alert=True)
        return
    if item.get("demo") and not ALLOW_DEMO_PAYMENTS:
        await callback.answer(
            "Демонстрационная позиция: покупка аккаунта пока недоступна. Используй бета-раздел Mini App только для проверки оплаты.",
            show_alert=True,
        )
        return
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title=item["title"],
        description=item["description"],
        payload=f"esim:{key}:{callback.from_user.id}",
        currency="XTR",
        prices=[LabeledPrice(label=item["title"], amount=item["stars"])],
        provider_token="",
    )
    await callback.answer()


def validate_webapp_init_data(init_data: str):
    if not init_data:
        return None
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", "")
    if not received_hash:
        return None
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
        user_id = int(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None
    if auth_date > int(time.time()) + 60 or int(time.time()) - auth_date > 86400:
        return None
    return {"id": user_id, "username": user.get("username", "")}


async def create_beta_invoice(request, bot: Bot):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Некорректный запрос."}, status=400)
    auth = validate_webapp_init_data(str(body.get("initData", "")))
    if not auth:
        return web.json_response({"error": "Не удалось подтвердить Telegram-пользователя. Открой Mini App через бота заново."}, status=401)
    country_key = str(body.get("country", ""))
    country_name = BETA_COUNTRIES.get(country_key)
    if not country_name:
        return web.json_response({"error": "Страна не найдена."}, status=400)
    payload = f"beta:{country_key}:{auth['id']}:{uuid.uuid4().hex}"
    created_at = datetime.now(timezone.utc).isoformat()
    with db() as con:
        con.execute(
            "INSERT INTO beta_invoices(payload, user_id, country_key, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (payload, auth["id"], country_key, created_at),
        )
    try:
        invoice_url = await bot.create_invoice_link(
            title="ELITE_USS · Бета-тест",
            description=f"Бета-тест оплаты для направления {country_name}. Это тестовый заказ, аккаунт не выдаётся.",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label="Бета-тест оплаты", amount=BETA_STARS_PRICES[country_key])],
        )
    except Exception:
        with db() as con:
            con.execute("UPDATE beta_invoices SET status='failed' WHERE payload=?", (payload,))
        log.exception("Could not create beta Stars invoice")
        return web.json_response({"error": "Telegram не смог создать счёт. Попробуй позже."}, status=502)
    return web.json_response({"invoice_url": invoice_url})


async def pre_checkout(query: PreCheckoutQuery):
    if query.invoice_payload.startswith("beta:"):
        parts = query.invoice_payload.split(":")
        valid = (
            len(parts) == 4
            and parts[1] in BETA_COUNTRIES
            and parts[2].isdigit()
            and int(parts[2]) == query.from_user.id
            and query.currency == "XTR"
            and query.total_amount == BETA_STARS_PRICES.get(parts[1], -1)
        )
        if valid:
            with db() as con:
                row = con.execute(
                    "SELECT status, user_id, created_at FROM beta_invoices WHERE payload=?",
                    (query.invoice_payload,),
                ).fetchone()
            valid = bool(row and row["status"] == "pending" and row["user_id"] == query.from_user.id)
            if valid:
                try:
                    created = datetime.fromisoformat(row["created_at"])
                    valid = (datetime.now(timezone.utc) - created).total_seconds() <= 86400
                except ValueError:
                    valid = False
        await query.answer(
            ok=valid,
            error_message=None if valid else "Этот тестовый счёт недействителен или устарел.",
        )
        return
    parts = query.invoice_payload.split(":")
    valid = (
        len(parts) == 3
        and parts[0] == "esim"
        and parts[1] in PRODUCTS
        and parts[2].isdigit()
        and int(parts[2]) == query.from_user.id
        and not PRODUCTS[parts[1]].get("demo")
    )
    await query.answer(
        ok=valid,
        error_message=None if valid else "Этот товар недоступен для покупки.",
    )


async def successful_payment(message: Message):
    payment = message.successful_payment
    parts = payment.invoice_payload.split(":")
    if parts and parts[0] == "beta":
        if (
            len(parts) != 4 or parts[1] not in BETA_COUNTRIES
            or not parts[2].isdigit() or int(parts[2]) != message.from_user.id
            or payment.currency != "XTR" or payment.total_amount != BETA_STARS_PRICES.get(parts[1], -1)
        ):
            await message.answer("Платёж получен, но тестовый заказ не удалось проверить. Напиши в поддержку.")
            log.error("Invalid beta payment payload from user_id=%s", message.from_user.id)
            return
        country_name = BETA_COUNTRIES[parts[1]]
        with db() as con:
            invoice = con.execute(
                "SELECT status, user_id FROM beta_invoices WHERE payload=?",
                (payment.invoice_payload,),
            ).fetchone()
            existing = con.execute(
                "SELECT id FROM orders WHERE telegram_payment_charge_id=?",
                (payment.telegram_payment_charge_id,),
            ).fetchone()
            if existing:
                # Telegram may retry the same successful-payment update; keep it idempotent.
                order_id = existing["id"]
            else:
                if not invoice or invoice["user_id"] != message.from_user.id or invoice["status"] != "pending":
                    await message.answer("Платёж получен, но счёт уже использован или не найден. Напиши в поддержку.")
                    log.error("Beta invoice unavailable for user_id=%s", message.from_user.id)
                    return
                # Claim this invoice exactly once before creating an order.
                claimed = con.execute(
                    "UPDATE beta_invoices SET status='paid' WHERE payload=? AND user_id=? AND status='pending'",
                    (payment.invoice_payload, message.from_user.id),
                )
                if claimed.rowcount != 1:
                    await message.answer("Платёж получен, но счёт уже обрабатывается. Напиши в поддержку.")
                    log.error("Beta invoice could not be claimed for user_id=%s", message.from_user.id)
                    return
                cur = con.execute(
                    """INSERT INTO orders
                    (user_id, username, product_key, product_title, stars, status,
                     telegram_payment_charge_id, provider_payment_charge_id, created_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        message.from_user.id, message.from_user.username or "",
                        f"beta_{parts[1]}", f"Бета-тест оплаты — {country_name}",
                        payment.total_amount, payment.telegram_payment_charge_id,
                        payment.provider_payment_charge_id, datetime.now(timezone.utc).isoformat(),
                    ),
                )
                order_id = cur.lastrowid
        await message.answer(
            f"✅ <b>Бета-оплата получена!</b>\nЗаказ: <b>#{order_id}</b>\nСтрана: {html.escape(country_name)}\nСписано: <b>{payment.total_amount} ⭐</b>\n\nЭто тестовый платёж. Аккаунт не выдаётся; заказ можно проверить или вернуть через поддержку.",
            parse_mode="HTML",
            reply_markup=main_menu(),
        )
        for admin_id in ADMIN_IDS:
            try:
                await message.bot.send_message(
                    admin_id,
                    f"🧪 Бета-платёж · заказ #{order_id}\nПокупатель: {message.from_user.id}"
                    f"\nСтрана: {country_name}\nОплата: {payment.total_amount} ⭐"
                    f"\nВозврат: /refund {order_id}",
                )
            except Exception:
                log.exception("Could not notify admin %s about beta payment", admin_id)
        return
    if (
        len(parts) != 3 or parts[0] != "esim"
        or not parts[2].isdigit()
        or int(parts[2]) != message.from_user.id
        or parts[1] not in PRODUCTS
    ):
        await message.answer(
            "Платёж получен, но заказ не удалось сопоставить. Обратись в поддержку."
        )
        log.error("Unmatched successful payment from user_id=%s", message.from_user.id)
        return

    key = parts[1]
    item = PRODUCTS[key]
    with db() as con:
        existing = con.execute(
            "SELECT id FROM orders WHERE telegram_payment_charge_id=?",
            (payment.telegram_payment_charge_id,),
        ).fetchone()
        if existing:
            order_id = existing["id"]
        else:
            cur = con.execute(
                """INSERT INTO orders
                (user_id, username, product_key, product_title, stars, status,
                 telegram_payment_charge_id, provider_payment_charge_id, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (
                    message.from_user.id,
                    message.from_user.username or "",
                    key,
                    item["title"],
                    payment.total_amount,
                    payment.telegram_payment_charge_id,
                    payment.provider_payment_charge_id,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            order_id = cur.lastrowid

    await message.answer(
        f"✅ Оплата получена!\nНомер заказа: <b>#{order_id}</b>\nСтатус: ожидает обработки.",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )
    for admin_id in ADMIN_IDS:
        try:
            await message.bot.send_message(
                admin_id,
                f"🆕 Заказ #{order_id}\nПокупатель: {message.from_user.id}"
                f"\nТовар: {item['title']}\nОплата: {payment.total_amount} ⭐"
                f"\nВыдать: /deliver {order_id} текст_с_данными"
                f"\nВозврат: /refund {order_id}",
            )
        except Exception:
            log.exception("Could not notify admin %s", admin_id)


async def orders(callback: CallbackQuery):
    with db() as con:
        rows = con.execute(
            """SELECT id, product_title, status, created_at
               FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10""",
            (callback.from_user.id,),
        ).fetchall()
    if not rows:
        text = "Пока заказов нет."
    else:
        text = "📦 <b>Твои заказы</b>\n" + "\n".join(
            f"#{row['id']} — {row['product_title']}\nСтатус: {row['status']}"
            for row in rows
        )
    await callback.message.edit_text(
        text, reply_markup=main_menu(), parse_mode="HTML"
    )
    await callback.answer()


async def support(callback: CallbackQuery):
    if not ADMIN_IDS:
        await callback.answer("Поддержка временно недоступна. Администратор ещё не настроен.", show_alert=True)
        return
    now = datetime.now(timezone.utc).isoformat()
    with db() as con:
        row = con.execute(
            "SELECT id FROM support_tickets WHERE user_id=? AND status IN ('open', 'claimed') ORDER BY id DESC LIMIT 1",
            (callback.from_user.id,),
        ).fetchone()
        if row:
            ticket_id = row["id"]
        else:
            cur = con.execute(
                """INSERT INTO support_tickets
                   (user_id, username, status, created_at, updated_at)
                   VALUES (?, ?, 'open', ?, ?)""",
                (callback.from_user.id, callback.from_user.username or "", now, now),
            )
            ticket_id = cur.lastrowid
        con.execute(
            """INSERT INTO support_sessions(user_id, ticket_id, active)
               VALUES (?, ?, 1)
               ON CONFLICT(user_id) DO UPDATE SET ticket_id=excluded.ticket_id, active=1""",
            (callback.from_user.id, ticket_id),
        )
    await callback.message.edit_text(
        f"💬 <b>Поддержка ELITE_USS</b>\n\nТвоя заявка <b>#{ticket_id}</b>. Напиши одним или несколькими сообщениями, что случилось. Мы ответим здесь через бота.\n\nЧтобы завершить обращение, дождись ответа поддержки.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await callback.answer()


async def support_incoming(message: Message, bot: Bot):
    if not message.from_user or not message.text or message.text.startswith("/"):
        return
    with db() as con:
        session = con.execute(
            "SELECT ticket_id, active FROM support_sessions WHERE user_id=?",
            (message.from_user.id,),
        ).fetchone()
        if not session or not session["active"]:
            return
        ticket_id = session["ticket_id"]
        ticket = con.execute(
            "SELECT status FROM support_tickets WHERE id=? AND user_id=?",
            (ticket_id, message.from_user.id),
        ).fetchone()
        if not ticket or ticket["status"] == "closed":
            con.execute("UPDATE support_sessions SET active=0 WHERE user_id=?", (message.from_user.id,))
            await message.answer("Эта заявка закрыта. Нажми «Поддержка» в меню, чтобы создать новую.")
            return
        now = datetime.now(timezone.utc).isoformat()
        con.execute(
            """INSERT INTO support_messages(ticket_id, sender_id, sender_role, message_text, created_at)
               VALUES (?, ?, 'user', ?, ?)""",
            (ticket_id, message.from_user.id, message.text, now),
        )
        con.execute("UPDATE support_tickets SET updated_at=? WHERE id=?", (now, ticket_id))
    username = f"@{message.from_user.username}" if message.from_user.username else "без username"
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"📩 <b>Заявка #{ticket_id}</b>\nОт: {username}\nID: <code>{message.from_user.id}</code>\n\n{html.escape(message.text)}\n\nКоманды: /take {ticket_id} · /reply {ticket_id} текст · /close {ticket_id}",
                parse_mode="HTML",
            )
        except Exception:
            log.exception("Could not forward support ticket %s to admin %s", ticket_id, admin_id)
    await message.answer(f"✅ Сообщение добавлено в заявку #{ticket_id}. Поддержка скоро ответит.")


async def support_tickets_list(message: Message):
    if not is_admin(message.from_user.id):
        return
    with db() as con:
        rows = con.execute(
            """SELECT id, user_id, status, assigned_admin_id, updated_at
               FROM support_tickets WHERE status IN ('open', 'claimed')
               ORDER BY updated_at DESC LIMIT 30"""
        ).fetchall()
    if not rows:
        await message.answer("Открытых заявок нет.")
        return
    await message.answer("\n".join(
        f"#{row['id']} | user {row['user_id']} | {row['status']} | ответственный: {row['assigned_admin_id'] or 'не назначен'}"
        for row in rows
    ))


async def support_take(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /take ID")
        return
    ticket_id = int(parts[1])
    with db() as con:
        cur = con.execute(
            """UPDATE support_tickets SET status='claimed', assigned_admin_id=?, updated_at=?
               WHERE id=? AND status IN ('open', 'claimed')""",
            (message.from_user.id, datetime.now(timezone.utc).isoformat(), ticket_id),
        )
    if cur.rowcount:
        await message.answer(f"✅ Заявка #{ticket_id} закреплена за тобой.")
    else:
        await message.answer("Открытая заявка не найдена или уже закрыта.")


async def support_reply(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: /reply ID текст ответа")
        return
    ticket_id, reply_text = int(parts[1]), parts[2]
    with db() as con:
        row = con.execute(
            "SELECT user_id, status FROM support_tickets WHERE id=?",
            (ticket_id,),
        ).fetchone()
        if not row or row["status"] == "closed":
            await message.answer("Открытая заявка не найдена.")
            return
    try:
        await bot.send_message(
            row["user_id"],
            f"💬 <b>Поддержка ELITE_USS · заявка #{ticket_id}</b>\n\n{html.escape(reply_text)}",
            parse_mode="HTML",
        )
    except Exception:
        log.exception("Could not reply to support ticket %s", ticket_id)
        await message.answer("Не удалось отправить ответ покупателю.")
        return
    with db() as con:
        now = datetime.now(timezone.utc).isoformat()
        con.execute(
            """INSERT INTO support_messages(ticket_id, sender_id, sender_role, message_text, created_at)
               VALUES (?, ?, 'admin', ?, ?)""",
            (ticket_id, message.from_user.id, reply_text, now),
        )
        con.execute("UPDATE support_tickets SET updated_at=? WHERE id=?", (now, ticket_id))
    await message.answer(f"✅ Ответ по заявке #{ticket_id} отправлен.")


async def support_close(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /close ID")
        return
    ticket_id = int(parts[1])
    with db() as con:
        row = con.execute("SELECT user_id FROM support_tickets WHERE id=? AND status!='closed'", (ticket_id,)).fetchone()
        if not row:
            await message.answer("Открытая заявка не найдена.")
            return
        con.execute("UPDATE support_tickets SET status='closed', updated_at=? WHERE id=?",
                    (datetime.now(timezone.utc).isoformat(), ticket_id))
        con.execute("UPDATE support_sessions SET active=0 WHERE user_id=?", (row["user_id"],))
    await bot.send_message(row["user_id"], f"🔒 Заявка #{ticket_id} закрыта. Если понадобится помощь снова, нажми «Поддержка» в меню.")
    await message.answer(f"Заявка #{ticket_id} закрыта.")


async def home(callback: CallbackQuery):
    await callback.message.edit_text(
        "✨ <b>ELITE_USS</b>\nВыбери раздел:",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await callback.answer()


async def my_id(message: Message):
    await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


async def terms(message: Message):
    await message.answer(
        "📄 <b>Условия бета-теста ELITE_USS</b>\n\n"
        "1. Бета-позиция нужна только для проверки работы оплаты Telegram Stars.\n"
        "2. При подтверждении счёта Telegram спишет цену выбранной страны в ⭐.\n"
        "3. Аккаунт Telegram по этому тестовому заказу не предоставляется.\n"
        "4. После успешного платежа бот сохранит тестовый заказ и его номер.\n"
        "5. По вопросам платежа используй /paysupport или кнопку «Поддержка» в меню бота.\n"
        "6. Возврат тестового платежа можно запросить через поддержку; при необходимости администратор проверит заказ и выполнит возврат через Telegram.\n\n"
        "Поддержка Telegram не обрабатывает споры по покупкам в этом боте.",
        parse_mode="HTML",
    )


async def pay_support(message: Message):
    await message.answer(
        "💬 <b>Поддержка по оплате ELITE_USS</b>\n\n"
        "Напиши нам через кнопку «Поддержка» в меню бота и укажи номер заказа, если он уже появился. "
        "Если заказ ещё не создан, приложи дату и примерное время платежа. "
        "Не отправляй коды входа или пароли.",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


async def admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "Админ-команды:\n"
        "/orders_pending — ожидающие заказы\n"
        "/deliver ID текст — выдать заказ\n"
        "/refund ID — вернуть Telegram Stars за заказ\n"
        "/tickets — список заявок поддержки\n"
        "/take ID — взять заявку\n"
        "/reply ID текст — ответить покупателю\n"
        "/close ID — закрыть заявку\n"
        "/review_approve ID — одобрить отзыв\n"
        "/review_reject ID — отклонить отзыв"
    )


async def pending_orders(message: Message):
    if not is_admin(message.from_user.id):
        return
    with db() as con:
        rows = con.execute(
            """SELECT id, user_id, product_title, stars, status
               FROM orders WHERE status IN ('pending', 'processing')
               ORDER BY id""",
        ).fetchall()
    if not rows:
        await message.answer("Ожидающих заказов нет.")
        return
    await message.answer("\n".join(
        f"#{row['id']} | user {row['user_id']} | {row['product_title']} | "
        f"{row['stars']} ⭐ | {row['status']}"
        for row in rows
    ))


async def deliver(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: /deliver ID текст_с_данными")
        return
    order_id, details = int(parts[1]), parts[2]
    with db() as con:
        row = con.execute(
            "SELECT user_id, status FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        if not row:
            await message.answer("Заказ не найден.")
            return
        if row["status"] != "pending":
            await message.answer(f"Нельзя выдать заказ со статусом: {row['status']}.")
            return
        claimed = con.execute(
            "UPDATE orders SET status='processing' WHERE id=? AND status='pending'",
            (order_id,),
        )
        if claimed.rowcount != 1:
            await message.answer("Этот заказ уже взят в обработку. Обнови список заказов.")
            return
    try:
        await bot.send_message(
            row["user_id"],
            f"🎉 Заказ #{order_id} обработан.\nДанные заказа:\n{details}",
        )
    except Exception:
        with db() as con:
            con.execute(
                "UPDATE orders SET status='pending' WHERE id=? AND status='processing'",
                (order_id,),
            )
        log.exception("Delivery failed for order %s", order_id)
        await message.answer("Не удалось отправить покупателю. Заказ возвращён в ожидание.")
        return
    with db() as con:
        con.execute(
            "UPDATE orders SET status='completed', activation_details=? WHERE id=?",
            (details, order_id),
        )
    await message.answer(f"Заказ #{order_id} успешно выдан.")


async def refund(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /refund ID")
        return
    order_id = int(parts[1])
    with db() as con:
        row = con.execute(
            """SELECT user_id, status, telegram_payment_charge_id, stars
               FROM orders WHERE id=?""",
            (order_id,),
        ).fetchone()
    if not row:
        await message.answer("Заказ не найден.")
        return
    if row["status"] == "refunded":
        await message.answer("Этот заказ уже отмечен как возвращённый.")
        return
    if not row["telegram_payment_charge_id"]:
        await message.answer(
            "Автоматический возврат невозможен: у этого старого заказа нет сохранённого "
            "Telegram payment charge ID. Для заказа №1 нужно обратиться в поддержку Telegram "
            "или проверить платёж в исходном сообщении об оплате. Не отмечаю заказ возвращённым."
        )
        return
    if row["status"] == "completed":
        await message.answer("Заказ уже выдан. Сначала свяжись с покупателем и проверь ситуацию.")
        return
    try:
        await bot.refund_star_payment(
            user_id=row["user_id"],
            telegram_payment_charge_id=row["telegram_payment_charge_id"],
        )
    except Exception:
        log.exception("Telegram Stars refund failed for order %s", order_id)
        await message.answer(
            "Telegram не подтвердил возврат. Заказ оставлен без изменения; проверь платёж и попробуй позже."
        )
        return
    with db() as con:
        con.execute(
            "UPDATE orders SET status='refunded', refunded_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), order_id),
        )
    try:
        await bot.send_message(
            row["user_id"],
            f"↩️ Возврат {row['stars']} ⭐ по заказу #{order_id} выполнен.",
        )
    except Exception:
        log.exception("Refunded, but could not notify buyer for order %s", order_id)
    await message.answer(f"Telegram подтвердил возврат по заказу #{order_id}: {row['stars']} ⭐.")



async def create_review(request, bot: Bot):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Некорректный запрос."}, status=400)
    auth = validate_webapp_init_data(str(body.get("initData", "")))
    if not auth:
        return web.json_response({"error": "Открой Mini App через Telegram заново."}, status=401)
    try:
        order_id = int(body.get("orderId", 0))
        rating = int(body.get("rating", 0))
    except (TypeError, ValueError):
        return web.json_response({"error": "Проверь номер заказа и оценку."}, status=400)
    review_text = str(body.get("text", "")).strip()
    if order_id <= 0 or rating < 1 or rating > 5 or len(review_text) < 5 or len(review_text) > 500:
        return web.json_response({"error": "Укажи номер заказа, оценку от 1 до 5 и отзыв от 5 до 500 символов."}, status=400)
    with db() as con:
        order = con.execute(
            """SELECT id FROM orders
               WHERE id=? AND user_id=? AND status='completed'
               AND product_key NOT GLOB 'beta_*'""",
            (order_id, auth["id"]),
        ).fetchone()
        if not order:
            return web.json_response({"error": "Отзыв можно оставить только по завершённому настоящему заказу."}, status=403)
        if con.execute("SELECT id FROM reviews WHERE order_id=?", (order_id,)).fetchone():
            return web.json_response({"error": "По этому заказу отзыв уже отправлен."}, status=409)
        display_name = str(auth.get("first_name") or auth.get("username") or "Покупатель")[:80]
        cur = con.execute(
            """INSERT INTO reviews
               (order_id, user_id, display_name, rating, review_text, status, created_at)
               VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
            (order_id, auth["id"], display_name, rating, review_text, datetime.now(timezone.utc).isoformat()),
        )
        review_id = cur.lastrowid
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"📝 Новый отзыв #{review_id}\nЗаказ: #{order_id}\nПокупатель: {html.escape(display_name)} "
                f"(ID {auth['id']})\nОценка: {'⭐' * rating}\n\n{html.escape(review_text)}"
                f"\n\nОдобрить: /review_approve {review_id}\nОтклонить: /review_reject {review_id}",
                parse_mode="HTML",
            )
        except Exception:
            log.exception("Could not notify admin %s about review %s", admin_id, review_id)
    return web.json_response({"ok": True, "message": "Отзыв отправлен на проверку. Спасибо!"})


async def list_reviews(request):
    with db() as con:
        rows = con.execute(
            """SELECT display_name, rating, review_text, created_at
               FROM reviews WHERE status='approved' ORDER BY id DESC LIMIT 50"""
        ).fetchall()
    return web.json_response({"reviews": [
        {"name": row["display_name"], "rating": row["rating"],
         "text": row["review_text"], "createdAt": row["created_at"]}
        for row in rows
    ]})


async def moderate_review(message: Message, approved: bool, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /review_approve ID" if approved else "Формат: /review_reject ID")
        return
    review_id = int(parts[1])
    with db() as con:
        row = con.execute("SELECT user_id, status FROM reviews WHERE id=?", (review_id,)).fetchone()
        if not row:
            await message.answer("Отзыв не найден.")
            return
        if row["status"] != "pending":
            await message.answer(f"Отзыв уже обработан: {row['status']}.")
            return
        con.execute(
            "UPDATE reviews SET status=?, moderated_at=? WHERE id=? AND status='pending'",
            ("approved" if approved else "rejected", datetime.now(timezone.utc).isoformat(), review_id),
        )
    await message.answer(f"Отзыв #{review_id} " + ("опубликован." if approved else "отклонён."))
    try:
        await bot.send_message(row["user_id"], "🎉 Твой отзыв опубликован." if approved else "Спасибо! Твой отзыв не прошёл модерацию.")
    except Exception:
        log.exception("Could not notify reviewer about review %s", review_id)


async def approve_review(message: Message, bot: Bot):
    await moderate_review(message, True, bot)


async def reject_review(message: Message, bot: Bot):
    await moderate_review(message, False, bot)


async def miniapp_page(request):
    response = web.FileResponse("index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


async def health(request):
    return web.json_response({"status": "ok", "app": "ELITE_USS"})


async def run_web_server(bot: Bot):
    app = web.Application()
    async def invoice_endpoint(request):
        return await create_beta_invoice(request, bot)
    app.router.add_post("/api/invoice", invoice_endpoint)
    async def review_endpoint(request):
        return await create_review(request, bot)
    app.router.add_post("/api/reviews", review_endpoint)
    app.router.add_get("/api/reviews", list_reviews)
    app.router.add_get("/", miniapp_page)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(
        runner, "0.0.0.0", int(os.getenv("PORT", "8080"))
    )
    await site.start()
    log.info("Mini App web server started")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in Railway Variables.")
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty: admin commands will not be available.")
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(start, CommandStart())
    dp.message.register(my_id, Command("myid"))
    dp.message.register(terms, Command("terms"))
    dp.message.register(pay_support, Command("paysupport"))
    dp.message.register(admin, Command("admin"))
    dp.message.register(pending_orders, Command("orders_pending"))
    dp.message.register(deliver, Command("deliver"))
    dp.message.register(refund, Command("refund"))
    dp.message.register(support_tickets_list, Command("tickets"))
    dp.message.register(support_take, Command("take"))
    dp.message.register(support_reply, Command("reply"))
    dp.message.register(support_close, Command("close"))
    dp.message.register(approve_review, Command("review_approve"))
    dp.message.register(reject_review, Command("review_reject"))
    dp.message.register(successful_payment, F.successful_payment)
    dp.message.register(support_incoming, F.text)
    dp.pre_checkout_query.register(pre_checkout)
    dp.callback_query.register(orders, F.data == "orders")
    dp.callback_query.register(support, F.data == "support")
    dp.callback_query.register(home, F.data == "home")
    dp.callback_query.register(buy, F.data.startswith("buy:"))
    await asyncio.gather(dp.start_polling(bot), run_web_server(bot))


if __name__ == "__main__":
    asyncio.run(main())
