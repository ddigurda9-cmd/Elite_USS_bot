import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
    InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "")
DB_PATH = os.getenv("DB_PATH", "elite_uss.db")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()

# Demo entries only. Replace with real supplier-backed plans and prices before sales.
PRODUCTS = {
    "eu_demo": {"title": "Europe eSIM (DEMO)", "stars": 1, "description": "Demo item — do not use for real sales."},
    "global_demo": {"title": "Global eSIM (DEMO)", "stars": 1, "description": "Demo item — do not use for real sales."},
}

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            product_key TEXT NOT NULL,
            product_title TEXT NOT NULL,
            stars INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            activation_details TEXT,
            created_at TEXT NOT NULL
        )""")

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def main_menu():
    rows = []
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(
            text="✨ Открыть ELITE_USS",
            web_app=WebAppInfo(url=WEBAPP_URL)
        )])
    rows.extend([
        [InlineKeyboardButton(text="🌍 Каталог eSIM", callback_data="catalog")],
        [InlineKeyboardButton(text="📦 Мои заказы", callback_data="orders")],
        [InlineKeyboardButton(text="💬 Поддержка", callback_data="support")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def catalog_menu():
    rows = []
    for key, item in PRODUCTS.items():
        rows.append([InlineKeyboardButton(
            text=f"{item['title']} — {item['stars']} ⭐",
            callback_data=f"buy:{key}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def start(message: Message):
    await message.answer(
        "✨ <b>ELITE_USS</b>\nМагазин eSIM. Выбери нужный раздел ниже.",
        reply_markup=main_menu(), parse_mode="HTML"
    )

async def show_catalog(callback: CallbackQuery):
    await callback.message.edit_text(
        "🌍 <b>Каталог eSIM</b>\nПозиции сейчас демонстрационные.",
        reply_markup=catalog_menu(), parse_mode="HTML"
    )
    await callback.answer()

async def buy(callback: CallbackQuery, bot: Bot):
    key = callback.data.split(":", 1)[1]
    item = PRODUCTS.get(key)
    if not item:
        await callback.answer("Товар не найден", show_alert=True)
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
    valid = len(parts) == 3 and parts[0] == "esim" and parts[1] in PRODUCTS
    await query.answer(ok=valid, error_message=None if valid else "Этот заказ недействителен.")

async def successful_payment(message: Message):
    payment = message.successful_payment
    parts = payment.invoice_payload.split(":")
    if len(parts) != 3 or parts[0] != "esim":
        await message.answer("Платёж получен, но payload не распознан. Напиши в поддержку.")
        return
    key = parts[1]
    item = PRODUCTS.get(key)
    if not item:
        await message.answer("Платёж получен. Свяжись с поддержкой для проверки заказа.")
        return
    with db() as con:
        cur = con.execute(
            "INSERT INTO orders (user_id, username, product_key, product_title, stars, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (message.from_user.id, message.from_user.username or "", key, item["title"],
             payment.total_amount, datetime.now(timezone.utc).isoformat())
        )
        order_id = cur.lastrowid
    await message.answer(
        f"✅ Оплата получена!\nНомер заказа: <b>#{order_id}</b>\nСтатус: ожидает обработки.",
        parse_mode="HTML", reply_markup=main_menu()
    )
    for admin_id in ADMIN_IDS:
        try:
            await message.bot.send_message(
                admin_id,
                f"🆕 Заказ #{order_id}\nПокупатель: {message.from_user.id}\nТовар: {item['title']}\nОплата: {payment.total_amount} ⭐\nВыдать: /deliver {order_id} текст_с_данными"
            )
        except Exception:
            logging.exception("Could not notify admin %s", admin_id)

async def orders(callback: CallbackQuery):
    with db() as con:
        rows = con.execute(
            "SELECT id, product_title, status, created_at FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (callback.from_user.id,)
        ).fetchall()
    if not rows:
        text = "Пока заказов нет."
    else:
        text = "📦 <b>Твои заказы</b>\n" + "\n".join(
            f"#{r['id']} — {r['product_title']}\nСтатус: {r['status']}" for r in rows
        )
    await callback.message.edit_text(text, reply_markup=main_menu(), parse_mode="HTML")
    await callback.answer()

async def support(callback: CallbackQuery):
    text = f"Поддержка: @{SUPPORT_USERNAME}" if SUPPORT_USERNAME else "Поддержка пока не настроена."
    await callback.message.edit_text(text, reply_markup=main_menu())
    await callback.answer()

async def home(callback: CallbackQuery):
    await callback.message.edit_text("✨ <b>ELITE_USS</b>\nВыбери раздел:", reply_markup=main_menu(), parse_mode="HTML")
    await callback.answer()

async def admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("Админ-команды:\n/orders_pending — ожидающие заказы\n/deliver ID текст — отметить заказ выполненным и отправить данные покупателю")

async def pending_orders(message: Message):
    if not is_admin(message.from_user.id):
        return
    with db() as con:
        rows = con.execute("SELECT id, user_id, product_title, stars FROM orders WHERE status='pending' ORDER BY id").fetchall()
    if not rows:
        await message.answer("Ожидающих заказов нет.")
        return
    await message.answer("\n".join(f"#{r['id']} | user {r['user_id']} | {r['product_title']} | {r['stars']} ⭐" for r in rows))

async def deliver(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        await message.answer("Формат: /deliver ID текст_с_данными")
        return
    order_id, details = int(parts[1]), parts[2]
    with db() as con:
        row = con.execute("SELECT user_id FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            await message.answer("Заказ не найден.")
            return
        con.execute("UPDATE orders SET status='completed', activation_details=? WHERE id=?", (details, order_id))
    await bot.send_message(row["user_id"], f"🎉 Заказ #{order_id} обработан.\nДанные активации eSIM:\n{details}")
    await message.answer(f"Заказ #{order_id} отмечен выполненным.")

async def miniapp_page(request):
    return web.FileResponse("index.html")

async def health(request):
    return web.json_response({"status": "ok", "app": "ELITE_USS"})

async def run_web_server():
    app = web.Application()
    app.router.add_get("/", miniapp_page)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
    await site.start()
    logging.info("Mini App web server started")

async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Set BOT_TOKEN in Railway Variables.")
    init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    dp.message.register(start, CommandStart())
    dp.message.register(admin, Command("admin"))
    dp.message.register(pending_orders, Command("orders_pending"))
    dp.message.register(deliver, Command("deliver"))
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
