import asyncio
import logging
import os
import sqlite3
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
WEBAPP_VERSION = "20261211-2"
ALLOW_DEMO_PAYMENTS = os.getenv("ALLOW_DEMO_PAYMENTS", "false").lower() == "true"

# Demo products are intentionally non-purchasable by default.
PRODUCTS = {
    "eu_demo": {
        "title": "Europe eSIM (DEMO)",
        "stars": 1,
        "description": "Демонстрационная позиция. Реальная eSIM пока не подключена.",
        "demo": True,
    },
    "global_demo": {
        "title": "Global eSIM (DEMO)",
        "stars": 1,
        "description": "Демонстрационная позиция. Реальная eSIM пока не подключена.",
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
        [InlineKeyboardButton(text="🌍 Каталог eSIM", callback_data="catalog")],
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
        "✨ <b>ELITE_USS</b>\nМагазин eSIM. Выбери нужный раздел ниже.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


async def show_catalog(callback: CallbackQuery):
    await callback.message.edit_text(
        "🌍 <b>Каталог eSIM</b>\nПозиции пока демонстрационные; реальные продажи ещё не включены.",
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
            "Это демонстрационный товар. Оплата отключена до подключения реального поставщика eSIM.",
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


async def pre_checkout(query: PreCheckoutQuery):
    parts = query.invoice_payload.split(":")
    valid = (
        len(parts) == 3
        and parts[0] == "esim"
        and parts[1] in PRODUCTS
        and parts[2].isdigit()
        and int(parts[2]) == query.from_user.id
        and (ALLOW_DEMO_PAYMENTS or not PRODUCTS[parts[1]].get("demo"))
    )
    await query.answer(
        ok=valid,
        error_message=None if valid else "Этот товар недоступен для покупки.",
    )


async def successful_payment(message: Message):
    payment = message.successful_payment
    parts = payment.invoice_payload.split(":")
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
    text = (
        f"Поддержка: @{SUPPORT_USERNAME}"
        if SUPPORT_USERNAME
        else "Поддержка пока не настроена."
    )
    await callback.message.edit_text(text, reply_markup=main_menu())
    await callback.answer()


async def home(callback: CallbackQuery):
    await callback.message.edit_text(
        "✨ <b>ELITE_USS</b>\nВыбери раздел:",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await callback.answer()


async def admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "Админ-команды:\n"
        "/orders_pending — ожидающие заказы\n"
        "/deliver ID текст — выдать заказ\n"
        "/refund ID — вернуть Telegram Stars за заказ"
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
        con.execute(
            "UPDATE orders SET status='processing' WHERE id=? AND status='pending'",
            (order_id,),
        )
    try:
        await bot.send_message(
            row["user_id"],
            f"🎉 Заказ #{order_id} обработан.\nДанные активации eSIM:\n{details}",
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


async def miniapp_page(request):
    response = web.FileResponse("index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


async def health(request):
    return web.json_response({"status": "ok", "app": "ELITE_USS"})


async def run_web_server():
    app = web.Application()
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
    dp.message.register(admin, Command("admin"))
    dp.message.register(pending_orders, Command("orders_pending"))
    dp.message.register(deliver, Command("deliver"))
    dp.message.register(refund, Command("refund"))
    dp.message.register(successful_payment, F.successful_payment)
    dp.pre_checkout_query.register(pre_checkout)
    dp.callback_query.register(show_catalog, F.data == "catalog")
    dp.callback_query.register(orders, F.data == "orders")
    dp.callback_query.register(support, F.data == "support")
    dp.callback_query.register(home, F.data == "home")
    dp.callback_query.register(buy, F.data.startswith("buy:"))
    await asyncio.gather(dp.start_polling(bot), run_web_server())


if __name__ == "__main__":
    asyncio.run(main())
