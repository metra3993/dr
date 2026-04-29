# -*- coding: utf-8 -*-
"""
Telegram-бот онлайн-буфета. Использует те же аккаунты и данные, что и сайт qwetest.
Перед запуском: настройте Django (см. README), создайте .env с TELEGRAM_BOT_TOKEN.
"""
import asyncio
import logging
import os
import sys
from pathlib import Path

# Подключаем Django (проект qwetest)
DR = Path(__file__).resolve().parent.parent
QWETEST = DR / "qwetest"
if not QWETEST.is_dir():
    raise SystemExit("Папка qwetest не найдена рядом с chatbot.")
sys.path.insert(0, str(QWETEST))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "freshmarket.settings")

import django
django.setup()

from asgiref.sync import sync_to_async
from telegram import BotCommand, MenuButtonCommands, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

from config import TELEGRAM_BOT_TOKEN

# Django-модели (импорт после setup)
from accounts.models import User, TelegramProfile
from products.models import Category, Product, Favorite
from orders.models import Cart, CartItem, Order, OrderItem

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# Состояния для входа по email/паролю
AUTH_EMAIL, AUTH_PASSWORD = 1, 2
PICKUP_TIME, ORDER_COMMENT = 3, 4

PICKUP_PLACE = "Буфет техникума"


# ---------- Вспомогательные функции (Django в sync, обёрнуты в sync_to_async) ----------

@sync_to_async
def get_user_by_telegram_id(telegram_id: int):
    try:
        profile = TelegramProfile.objects.select_related("user").get(telegram_id=telegram_id)
        return profile.user
    except TelegramProfile.DoesNotExist:
        return None


@sync_to_async
def get_or_create_cart(user):
    cart, _ = Cart.objects.get_or_create(user=user)
    return cart


@sync_to_async
def get_categories():
    return list(Category.objects.order_by("name"))


@sync_to_async
def get_products_by_category(category_id):
    return list(
        Product.objects.filter(category_id=category_id, is_available=True)
        .order_by("name")
    )


@sync_to_async
def get_product(product_id):
    try:
        return Product.objects.get(pk=product_id, is_available=True)
    except Product.DoesNotExist:
        return None


@sync_to_async
def add_to_cart(user, product_id, quantity=1):
    product = Product.objects.filter(pk=product_id, is_available=True).first()
    if not product:
        return False, "Товар не найден."
    cart, _ = Cart.objects.get_or_create(user=user)
    stock = product.stock
    item, created = CartItem.objects.get_or_create(cart=cart, product=product, defaults={"quantity": quantity})
    if not created:
        item.quantity += quantity
        item.save()
    if item.quantity > stock:
        item.quantity = stock
        item.save()
        return True, f"Добавлено (макс. {stock} шт.)."
    return True, f"{product.name} добавлен в корзину."


@sync_to_async
def update_cart_item(user, item_id, delta):
    try:
        item = CartItem.objects.select_related("cart", "product").get(pk=item_id, cart__user=user)
    except CartItem.DoesNotExist:
        return None, None
    item.quantity += delta
    if item.quantity <= 0:
        item.delete()
        cart = Cart.objects.get(user=user)
        return cart.total_items, float(cart.total_price)
    item.save()
    cart = item.cart
    return cart.total_items, float(cart.total_price)


@sync_to_async
def remove_cart_item(user, item_id):
    try:
        item = CartItem.objects.get(pk=item_id, cart__user=user)
        item.delete()
        return True
    except CartItem.DoesNotExist:
        return False


@sync_to_async
def get_cart_items(user):
    cart = Cart.objects.filter(user=user).first()
    if not cart:
        return [], 0, 0
    items = list(cart.items.select_related("product").all())
    return items, cart.total_items, float(cart.total_price)


@sync_to_async
def create_order_from_cart(user, payment_method, pickup_time, comment):
    cart = Cart.objects.filter(user=user).prefetch_related("items__product").first()
    if not cart or not cart.items.exists():
        return None, "Корзина пуста."
    total = cart.total_price
    order = Order.objects.create(
        user=user,
        full_name=user.get_full_name() or user.email,
        email=user.email,
        phone=getattr(user, "phone", "") or "",
        delivery_address=PICKUP_PLACE,
        total_price=total,
        delivery_price=0,
        payment_method=payment_method,
        pickup_time=pickup_time or "",
        message=comment or "",
        status="pending",
        payment_status="unpaid",
    )
    for citem in cart.items.all():
        OrderItem.objects.create(order=order, product=citem.product, quantity=citem.quantity, price=citem.product.price)
        citem.product.stock -= citem.quantity
        citem.product.save()
    cart.items.all().delete()
    return order, None


@sync_to_async
def get_user_orders(user, limit=10):
    return list(Order.objects.filter(user=user).prefetch_related("items__product").order_by("-created_at")[:limit])


@sync_to_async
def get_order_for_user(user, order_id):
    try:
        return Order.objects.prefetch_related("items__product").get(pk=order_id, user=user)
    except Order.DoesNotExist:
        return None


@sync_to_async
def cancel_order_for_user(user, order_id):
    """Отменить заказ (только pending), вернуть остатки на склад."""
    try:
        order = Order.objects.prefetch_related("items__product").get(pk=order_id, user=user)
        if order.status != "pending":
            return False, "Отменить можно только заказ в статусе «Создан»."
        order.status = "cancelled"
        order.save(update_fields=["status"])
        for oi in order.items.all():
            oi.product.stock += oi.quantity
            oi.product.save()
        return True, None
    except Order.DoesNotExist:
        return False, "Заказ не найден."


@sync_to_async
def repeat_order_into_cart(user, order_id):
    """Добавить все товары из заказа в корзину (повторить заказ)."""
    try:
        order = Order.objects.prefetch_related("items__product").get(pk=order_id, user=user)
    except Order.DoesNotExist:
        return False, "Заказ не найден."
    cart, _ = Cart.objects.get_or_create(user=user)
    added = 0
    for oi in order.items.all():
        if not oi.product.is_available or oi.product.stock <= 0:
            continue
        qty = min(oi.quantity, oi.product.stock)
        item, created = CartItem.objects.get_or_create(cart=cart, product=oi.product, defaults={"quantity": qty})
        if not created:
            item.quantity = min(item.quantity + qty, oi.product.stock)
            item.save()
        added += 1
    return True, added


@sync_to_async
def get_user_favorites(user):
    return list(Favorite.objects.filter(user=user).select_related("product", "product__category").order_by("-added_at")[:50])


@sync_to_async
def toggle_favorite(user, product_id):
    product = Product.objects.filter(pk=product_id, is_available=True).first()
    if not product:
        return False, False
    fav, created = Favorite.objects.get_or_create(user=user, product=product)
    if not created:
        fav.delete()
        return True, False
    return True, True


@sync_to_async
def is_favorite(user, product_id):
    return Favorite.objects.filter(user=user, product_id=product_id).exists()


@sync_to_async
def authenticate_user(email, password):
    from django.contrib.auth import authenticate
    user = authenticate(username=email, password=password)
    return user


@sync_to_async
def link_telegram_to_user(user, telegram_id, telegram_username):
    TelegramProfile.objects.update_or_create(
        user=user,
        defaults={"telegram_id": telegram_id, "telegram_username": telegram_username or ""},
    )


# ---------- Клавиатуры ----------

def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 Меню (каталог)", callback_data="menu")],
        [InlineKeyboardButton("🛍 Корзина", callback_data="cart")],
        [InlineKeyboardButton("📋 Мои заказы", callback_data="orders")],
        [InlineKeyboardButton("❤ Избранное", callback_data="favorites")],
        [InlineKeyboardButton("👤 Профиль", callback_data="profile")],
        [InlineKeyboardButton("❓ Помощь", callback_data="help")],
    ])


def back_to_menu_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("◀ В главное меню", callback_data="main")]])


def _callback_message_is_non_plain_text(msg) -> bool:
    """У сообщения нет «тела текста» для editMessageText (например, карточка товара с фото)."""
    if msg is None:
        return False
    return bool(
        msg.photo
        or msg.video
        or msg.animation
        or msg.audio
        or msg.voice
        or msg.sticker
        or msg.document
    )


async def replace_callback_message(
    query,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    reply_markup=None,
    parse_mode=None,
):
    """Редактирует текст сообщения с inline-кнопками; для фото/медиа — удаляет и шлёт новое текстовое."""
    msg = query.message
    if msg is None:
        return
    if _callback_message_is_non_plain_text(msg):
        try:
            await msg.delete()
        except Exception as exc:
            logger.warning("Не удалось удалить сообщение перед показом текста: %s", exc)
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )
        return
    kwargs = {"text": text, "reply_markup": reply_markup}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    await query.edit_message_text(**kwargs)


# ---------- Обработчики ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    telegram_id = update.effective_user.id
    username = (update.effective_user.username or "").strip()
    user = await get_user_by_telegram_id(telegram_id)
    if user:
        await update.message.reply_text(
            f"Снова здравствуйте, {user.get_full_name() or user.email}! Чем могу помочь?",
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END
    await update.message.reply_text(
        "Добро пожаловать в бот онлайн-буфета. Чтобы пользоваться корзиной и заказами, "
        "нужно войти под аккаунтом с сайта. Введите ваш email:"
    )
    return AUTH_EMAIL


async def auth_email(update: Update, context: ContextTypes.DEFAULT_TYPE):
    email = (update.message.text or "").strip().lower()
    if not email or "@" not in email:
        await update.message.reply_text("Введите корректный email.")
        return AUTH_EMAIL
    context.user_data["auth_email"] = email
    await update.message.reply_text("Теперь введите пароль:")
    return AUTH_PASSWORD


async def auth_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    password = update.message.text
    email = context.user_data.get("auth_email")
    if not email:
        await update.message.reply_text("Начните снова: /start")
        return ConversationHandler.END
    user = await authenticate_user(email, password)
    if not user:
        await update.message.reply_text("Неверный email или пароль. Попробуйте снова или введите email заново.")
        context.user_data.pop("auth_email", None)
        return AUTH_EMAIL
    if not user.is_client():
        await update.message.reply_text("В боте могут войти только клиенты. Используйте сайт для роли менеджера/админа.")
        return ConversationHandler.END
    telegram_id = update.effective_user.id
    username = (update.effective_user.username or "").strip()
    await link_telegram_to_user(user, telegram_id, username)
    await update.message.reply_text(
        f"Вы вошли как {user.get_full_name() or user.email}. Теперь вам доступны меню, корзина и заказы.",
        reply_markup=main_menu_keyboard(),
    )
    context.user_data.pop("auth_email", None)
    return ConversationHandler.END


async def cancel_auth(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("auth_email", None)
    await update.message.reply_text("Вход отменён. Нажмите /start когда будете готовы.")
    return ConversationHandler.END


async def register_bot_commands(application: Application) -> None:
    """Список команд у кнопки «Меню» + сброс кнопки меню на список команд (не Mini App из BotFather)."""
    try:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Главное меню"),
                BotCommand("subscriptions", "Моя подписка / инструкции"),
                BotCommand("referral", "Реферальная программа"),
                BotCommand("support", "Поддержка"),
            ]
        )
        await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        logger.info("Команды бота и кнопка «Меню» (список /команд) отправлены в Telegram.")
    except Exception:
        logger.exception("Не удалось установить команды меню в Telegram — проверьте токен и сеть.")


async def subscriptions_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "📋 *Инструкции*\n\n"
        "1. Войдите через /start (email и пароль от сайта буфета).\n"
        "2. Откройте «Меню (каталог)», выберите категорию и товар.\n"
        "3. В корзине нажмите «Оформить заказ», выберите оплату и при необходимости время и комментарий.\n\n"
        "Заказы и корзина совпадают с сайтом."
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def referral_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👥 *Реферальная программа*\n\nПока не подключена.",
        parse_mode="Markdown",
    )


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "💬 *Поддержка*\n\n"
        "По вопросам заказа и аккаунта — через контакты на сайте буфета. Краткая справка по боту: /help",
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /help — краткая справка по боту."""
    text = (
        "🛒 *Бот онлайн-буфета*\n\n"
        "• /start — войти или открыть меню\n"
        "• /help — эта справка\n"
        "• /subscriptions — инструкции по заказу\n"
        "• /referral — реферальная программа\n"
        "• /support — поддержка\n\n"
        "После входа доступны:\n"
        "• *Меню* — категории и товары, добавление в корзину и в избранное\n"
        "• *Корзина* — просмотр, изменение количества, оформление заказа\n"
        "• *Мои заказы* — список заказов, детали, повторить или отменить\n"
        "• *Избранное* — список избранных товаров, добавить в корзину\n"
        "• *Профиль* — ваши данные\n\n"
        "Аккаунт общий с сайтом: корзина и заказы синхронизированы."
    )
    if update.message:
        await update.message.reply_text(text, parse_mode="Markdown")
    else:
        await update.callback_query.answer()
        await replace_callback_message(
            update.callback_query,
            context,
            text,
            parse_mode="Markdown",
            reply_markup=back_to_menu_keyboard(),
        )


async def main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    await replace_callback_message(query, context,"Выберите действие:", reply_markup=main_menu_keyboard())


async def menu_categories(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    cats = await get_categories()
    rows = [[InlineKeyboardButton(f"{c.icon or '📦'} {c.name}", callback_data=f"cat_{c.id}")] for c in cats]
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,"Выберите категорию:", reply_markup=InlineKeyboardMarkup(rows))


PAGE_SIZE = 8


async def menu_category_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    data = query.data
    if not data.startswith("cat_"):
        return
    parts = data.split("_")
    try:
        cat_id = int(parts[1])
        if len(parts) > 2 and parts[2].startswith("p"):
            page = int(parts[2][1:])
        else:
            page = 0
    except (IndexError, ValueError):
        cat_id = int(parts[1])
        page = 0
    products = await get_products_by_category(cat_id)
    if not products:
        await replace_callback_message(query, context,"В этой категории пока нет товаров.", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("◀ К категориям", callback_data="menu")],
            [InlineKeyboardButton("◀ В главное меню", callback_data="main")],
        ]))
        return
    total = len(products)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    products_page = products[start : start + PAGE_SIZE]
    lines = [f"Страница {page + 1} из {total_pages}\n"]
    for p in products_page:
        price = p.final_price
        line = f"• {p.name} — {price:.0f} ₽"
        if p.discount_percent:
            line += f" (скидка {p.discount_percent}%)"
        line += f" (остаток: {p.stock})"
        lines.append(line)
    text = "\n".join(lines)
    rows = []
    for p in products_page:
        rows.append([
            InlineKeyboardButton("📷", callback_data=f"prod_{p.id}"),
            InlineKeyboardButton(f"➕ {p.name[:22]}", callback_data=f"add_{p.id}"),
            InlineKeyboardButton("❤", callback_data=f"fav_{p.id}"),
        ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Пред", callback_data=f"cat_{cat_id}_p{page - 1}"))
    nav.append(InlineKeyboardButton(f"Стр. {page + 1}/{total_pages}", callback_data=f"cat_{cat_id}_p{page}"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("След ▶", callback_data=f"cat_{cat_id}_p{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton("◀ К категориям", callback_data="menu")])
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,text[:4000], reply_markup=InlineKeyboardMarkup(rows))


async def product_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Карточка товара: фото (если есть), описание, кнопки В корзину и В избранное."""
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    data = query.data
    if not data.startswith("prod_"):
        return
    try:
        product_id = int(data.split("_")[1])
    except (IndexError, ValueError):
        return
    product = await get_product(product_id)
    if not product:
        await query.answer("Товар не найден", show_alert=True)
        return
    caption = (
        f"*{product.name}*\n"
        f"{product.final_price:.0f} ₽"
    )
    if product.discount_percent:
        caption += f" (скидка {product.discount_percent}%)"
    caption += f"\nОстаток: {product.stock}"
    if product.description:
        caption += f"\n\n{product.description[:300]}"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ В корзину", callback_data=f"add_{product.id}"),
            InlineKeyboardButton("❤ В избранное", callback_data=f"fav_{product.id}"),
        ],
        [InlineKeyboardButton("◀ К категории", callback_data=f"cat_{product.category_id}")],
        [InlineKeyboardButton("◀ В главное меню", callback_data="main")],
    ])
    chat_id = update.effective_chat.id
    if product.image_url:
        try:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=product.image_url,
                caption=caption,
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            await context.bot.send_message(
                chat_id=chat_id,
                text=caption,
                parse_mode="Markdown",
                reply_markup=kb,
            )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode="Markdown",
            reply_markup=kb,
        )


async def add_product_to_cart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await query.answer("Сначала войдите: /start", show_alert=True)
        return
    data = query.data
    if not data.startswith("add_"):
        await query.answer()
        return
    try:
        product_id = int(data.split("_")[1])
    except (IndexError, ValueError):
        await query.answer()
        return
    ok, msg = await add_to_cart(user, product_id, 1)
    # Ровно один query.answer на callback — иначе второй вызов не сработает (уже отвечено).
    notice = f"✅ {msg}" if ok else msg
    await query.answer(notice[:200], show_alert=True)


async def toggle_favorite_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await query.answer("Войдите: /start", show_alert=True)
        return
    data = query.data
    if not data.startswith("fav_"):
        return
    try:
        product_id = int(data.split("_")[1])
    except (IndexError, ValueError):
        await query.answer()
        return
    ok, added = await toggle_favorite(user, product_id)
    if not ok:
        await query.answer("Товар недоступен", show_alert=True)
        return
    msg = "Добавлено в избранное ❤" if added else "Убрано из избранного"
    await query.answer(msg, show_alert=True)


async def cart_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    items, total_count, total_price = await get_cart_items(user)
    if not items:
        await replace_callback_message(query, context,
            "Корзина пуста. Перейдите в меню, чтобы добавить товары.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 В меню", callback_data="menu")],
                [InlineKeyboardButton("◀ В главное меню", callback_data="main")],
            ]),
        )
        return
    lines = ["🛍 *Корзина:*\n"]
    for it in items:
        lines.append(f"• {it.product.name} × {it.quantity} = {it.total_price:.0f} ₽")
    lines.append(f"\n*Итого: {total_price:.0f} ₽* ({total_count} шт.)")
    text = "\n".join(lines)
    rows = []
    for it in items:
        rows.append([
            InlineKeyboardButton(f"➖ {it.product.name[:15]}", callback_data=f"cart_minus_{it.id}"),
            InlineKeyboardButton(f"➕", callback_data=f"cart_plus_{it.id}"),
        ])
    rows.append([InlineKeyboardButton("✅ Оформить заказ", callback_data="checkout")])
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def cart_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await query.answer("Войдите: /start", show_alert=True)
        return
    data = query.data
    if data.startswith("cart_plus_"):
        try:
            item_id = int(data.split("_")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        total_count, total_price = await update_cart_item(user, item_id, 1)
    elif data.startswith("cart_minus_"):
        try:
            item_id = int(data.split("_")[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        total_count, total_price = await update_cart_item(user, item_id, -1)
    else:
        await query.answer()
        return
    if total_count is not None:
        await query.answer("Корзина обновлена")
        # Обновляем сообщение корзины
        items, _, total_price = await get_cart_items(user)
        if not items:
            await replace_callback_message(query, context,
                "Корзина пуста.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀ В главное меню", callback_data="main")]]),
            )
            return
        lines = ["🛍 *Корзина:*\n"]
        for it in items:
            lines.append(f"• {it.product.name} × {it.quantity} = {it.total_price:.0f} ₽")
        lines.append(f"\n*Итого: {total_price:.0f} ₽*")
        rows = []
        for it in items:
            rows.append([
                InlineKeyboardButton(f"➖ {it.product.name[:15]}", callback_data=f"cart_minus_{it.id}"),
                InlineKeyboardButton(f"➕", callback_data=f"cart_plus_{it.id}"),
            ])
        rows.append([InlineKeyboardButton("✅ Оформить заказ", callback_data="checkout")])
        rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
        await replace_callback_message(query, context,"\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))
    else:
        await query.answer()


async def checkout_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    items, total_count, total_price = await get_cart_items(user)
    if not items:
        await query.answer("Корзина пуста", show_alert=True)
        return
    context.user_data["checkout_total"] = total_price
    await replace_callback_message(query, context,
        f"Оформление заказа. Итого: {total_price:.0f} ₽.\n\n"
        "Выберите способ оплаты:",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Наличными при получении", callback_data="pay_cash")],
            [InlineKeyboardButton("Картой (онлайн)", callback_data="pay_online")],
            [InlineKeyboardButton("Отмена", callback_data="cart")],
        ]),
    )


async def checkout_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        return
    if query.data == "pay_cash":
        context.user_data["payment_method"] = "cash"
    elif query.data == "pay_online":
        context.user_data["payment_method"] = "online"
    else:
        return
    await replace_callback_message(query, context,
        "Введите удобное время выдачи (например: 12:30 или после 14:00) или нажмите «Пропустить».",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Пропустить", callback_data="checkout_skip_time")]]),
    )


async def checkout_skip_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["pickup_time"] = ""
    await replace_callback_message(query, context,
        "Добавьте комментарий к заказу (или нажмите «Без комментария»):",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Без комментария", callback_data="checkout_skip_comment")]]),
    )


async def checkout_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Один обработчик для ввода времени выдачи и комментария к заказу.
    Вызывается и из ConversationHandler.END, и как отдельный MessageHandler — возвращаем END, чтобы не менять состояние диалога.
    """
    if update.callback_query or not update.message or not update.message.text:
        return ConversationHandler.END
    try:
        user = await get_user_by_telegram_id(update.effective_user.id)
        if not user:
            await update.message.reply_text("Сначала войдите: /start")
            return ConversationHandler.END
        if "payment_method" not in context.user_data:
            await update.message.reply_text(
                "Оформление заказа не начато. Нажмите «Корзина» → «Оформить заказ» в меню бота.",
                reply_markup=main_menu_keyboard(),
            )
            return ConversationHandler.END
        text = (update.message.text or "").strip()[:500]
        if "pickup_time" not in context.user_data:
            context.user_data["pickup_time"] = text[:100]
            await update.message.reply_text(
                "Добавьте комментарий к заказу или нажмите «Без комментария» в меню бота.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Без комментария", callback_data="checkout_skip_comment")]]),
            )
            return ConversationHandler.END
        if "comment" not in context.user_data:
            context.user_data["comment"] = text
            payment = context.user_data.get("payment_method", "cash")
            pickup_time = context.user_data.get("pickup_time", "")
            comment = context.user_data.get("comment", "")
            await update.message.reply_text(
                f"Подтвердите заказ:\n\n"
                f"Оплата: {'Наличными' if payment == 'cash' else 'Картой (онлайн)'}\n"
                f"Время: {pickup_time or '—'}\n"
                f"Комментарий: {comment or '—'}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Подтвердить заказ", callback_data="checkout_confirm")],
                    [InlineKeyboardButton("Отмена", callback_data="cart")],
                ]),
            )
        return ConversationHandler.END
    except Exception as e:
        logger.exception("Ошибка при обработке сообщения оформления заказа: %s", e)
        await update.message.reply_text(
            "Произошла ошибка. Попробуйте снова: нажмите «Корзина» → «Оформить заказ».",
            reply_markup=main_menu_keyboard(),
        )
        return ConversationHandler.END


async def checkout_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        return
    payment = context.user_data.get("payment_method", "cash")
    pickup_time = context.user_data.get("pickup_time", "")
    comment = context.user_data.get("comment", "")
    order, err = await create_order_from_cart(user, payment, pickup_time, comment)
    for k in ("payment_method", "pickup_time", "comment", "checkout_total"):
        context.user_data.pop(k, None)
    if err:
        await replace_callback_message(query, context,err, reply_markup=back_to_menu_keyboard())
        return
    pay_text = "Наличными при получении" if payment == "cash" else "Картой (онлайн)"
    text = (
        f"✅ Заказ оформлен!\n\n"
        f"Номер заказа: *{order.order_number}*\n"
        f"Сумма: {order.total_price:.0f} ₽\n"
        f"Оплата: {pay_text}\n"
        f"Точка выдачи: {PICKUP_PLACE}\n"
    )
    if pickup_time:
        text += f"Время выдачи: {pickup_time}\n"
    if payment == "online":
        text += "\nОплатить заказ можно на сайте в личном кабинете."
    await replace_callback_message(query, context,text, parse_mode="Markdown", reply_markup=main_menu_keyboard())


async def checkout_skip_comment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["comment"] = ""
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        return
    payment = context.user_data.get("payment_method", "cash")
    pickup_time = context.user_data.get("pickup_time", "")
    await replace_callback_message(query, context,
        f"Подтвердите заказ:\n\n"
        f"Оплата: {'Наличными' if payment == 'cash' else 'Картой (онлайн)'}\n"
        f"Время: {pickup_time or '—'}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить заказ", callback_data="checkout_confirm")],
            [InlineKeyboardButton("Отмена", callback_data="cart")],
        ]),
    )


async def orders_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    orders = await get_user_orders(user)
    if not orders:
        await replace_callback_message(query, context,
            "У вас пока нет заказов.",
            reply_markup=back_to_menu_keyboard(),
        )
        return
    lines = ["📋 *Ваши заказы:*\nНажмите на заказ — состав и действия.\n"]
    for o in orders:
        status = dict(Order.STATUS_CHOICES).get(o.status, o.status)
        lines.append(f"• {o.order_number} — {o.total_price:.0f} ₽ ({status})")
    rows = [[InlineKeyboardButton(o.order_number, callback_data=f"order_{o.id}")] for o in orders]
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,
        "\n".join(lines)[:4000],
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def order_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    data = query.data
    if not data.startswith("order_"):
        return
    try:
        order_id = int(data.split("_")[1])
    except (IndexError, ValueError):
        return
    order = await get_order_for_user(user, order_id)
    if not order:
        await query.answer("Заказ не найден", show_alert=True)
        return
    status = dict(Order.STATUS_CHOICES).get(order.status, order.status)
    lines = [f"📋 *{order.order_number}* — {status}\n", f"Сумма: {order.total_price:.0f} ₽\n"]
    for oi in order.items.all():
        lines.append(f"• {oi.product.name} × {oi.quantity} — {oi.total_price:.0f} ₽")
    if order.pickup_time:
        lines.append(f"\nВремя выдачи: {order.pickup_time}")
    if order.message:
        lines.append(f"Комментарий: {order.message}")
    rows = []
    if order.status == "pending":
        rows.append([InlineKeyboardButton("❌ Отменить заказ", callback_data=f"cancel_order_{order.id}")])
    rows.append([InlineKeyboardButton("🔄 Повторить заказ (в корзину)", callback_data=f"repeat_{order.id}")])
    rows.append([InlineKeyboardButton("◀ К списку заказов", callback_data="orders")])
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,
        "\n".join(lines),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def repeat_order_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await query.answer("Войдите: /start", show_alert=True)
        return
    data = query.data
    if not data.startswith("repeat_"):
        return
    try:
        order_id = int(data.split("_")[1])
    except (IndexError, ValueError):
        return
    ok, added = await repeat_order_into_cart(user, order_id)
    if not ok:
        await query.answer("Заказ не найден", show_alert=True)
        return
    await query.answer(f"В корзину добавлено позиций: {added}", show_alert=True)


async def cancel_order_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    data = query.data
    if not data.startswith("cancel_order_"):
        return
    try:
        order_id = int(data.split("_")[2])
    except (IndexError, ValueError):
        return
    ok, err = await cancel_order_for_user(user, order_id)
    if not ok:
        await query.answer(err or "Не удалось отменить", show_alert=True)
        return
    await query.answer("Заказ отменён", show_alert=True)
    # Обновить сообщение — показать список заказов снова
    orders = await get_user_orders(user)
    if not orders:
        await replace_callback_message(query, context,"У вас пока нет заказов.", reply_markup=back_to_menu_keyboard())
        return
    lines = ["📋 *Ваши заказы:*\n"]
    for o in orders:
        status = dict(Order.STATUS_CHOICES).get(o.status, o.status)
        lines.append(f"• {o.order_number} — {o.total_price:.0f} ₽ ({status})")
    rows = [[InlineKeyboardButton(o.order_number, callback_data=f"order_{o.id}")] for o in orders]
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,"\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def favorites_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    favs = await get_user_favorites(user)
    if not favs:
        await replace_callback_message(query, context,
            "В избранном пока ничего нет. Добавляйте товары из меню (кнопка ❤ у товара).",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛒 В меню", callback_data="menu")],
                [InlineKeyboardButton("◀ В главное меню", callback_data="main")],
            ]),
        )
        return
    lines = ["❤ *Избранное:*\n"]
    for f in favs:
        p = f.product
        lines.append(f"• {p.name} — {p.final_price:.0f} ₽")
    rows = []
    for f in favs:
        p = f.product
        rows.append([
            InlineKeyboardButton(f"➕ {p.name[:20]}", callback_data=f"add_{p.id}"),
            InlineKeyboardButton("Убрать", callback_data=f"fav_{p.id}"),
        ])
    rows.append([InlineKeyboardButton("◀ В главное меню", callback_data="main")])
    await replace_callback_message(query, context,"\n".join(lines)[:4000], parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def profile_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = await get_user_by_telegram_id(query.from_user.id)
    if not user:
        await replace_callback_message(query, context,"Сначала войдите: /start")
        return
    name = user.get_full_name() or user.email
    text = f"👤 *Профиль*\n\nИмя: {name}\nEmail: {user.email}\nТелефон: {user.phone or '—'}"
    await replace_callback_message(query, context,text, parse_mode="Markdown", reply_markup=back_to_menu_keyboard())


def main():
    application = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(register_bot_commands)
        .build()
    )

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            AUTH_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, auth_email)],
            AUTH_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND, auth_password)],
            # Когда пользователь уже вошёл (состояние END), его текстовые сообщения (время, комментарий) обрабатываем здесь
            ConversationHandler.END: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_text_message),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_auth)],
    )
    application.add_handler(conv)
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("subscriptions", subscriptions_command))
    application.add_handler(CommandHandler("referral", referral_command))
    application.add_handler(CommandHandler("support", support_command))

    application.add_handler(CallbackQueryHandler(main_menu, pattern="^main$"))
    application.add_handler(CallbackQueryHandler(help_command, pattern="^help$"))
    application.add_handler(CallbackQueryHandler(menu_categories, pattern="^menu$"))
    application.add_handler(CallbackQueryHandler(menu_category_products, pattern="^cat_"))
    application.add_handler(CallbackQueryHandler(product_detail, pattern="^prod_"))
    application.add_handler(CallbackQueryHandler(add_product_to_cart, pattern="^add_"))
    application.add_handler(CallbackQueryHandler(toggle_favorite_handler, pattern="^fav_"))
    application.add_handler(CallbackQueryHandler(cart_view, pattern="^cart$"))
    application.add_handler(CallbackQueryHandler(cart_edit, pattern="^cart_(plus|minus)_"))
    application.add_handler(CallbackQueryHandler(checkout_start, pattern="^checkout$"))
    application.add_handler(CallbackQueryHandler(checkout_payment, pattern="^pay_(cash|online)$"))
    application.add_handler(CallbackQueryHandler(checkout_skip_time, pattern="^checkout_skip_time$"))
    application.add_handler(CallbackQueryHandler(checkout_skip_comment, pattern="^checkout_skip_comment$"))
    application.add_handler(CallbackQueryHandler(checkout_confirm, pattern="^checkout_confirm$"))
    application.add_handler(CallbackQueryHandler(orders_list, pattern="^orders$"))
    application.add_handler(CallbackQueryHandler(order_detail, pattern="^order_"))
    application.add_handler(CallbackQueryHandler(repeat_order_handler, pattern="^repeat_"))
    application.add_handler(CallbackQueryHandler(cancel_order_handler, pattern="^cancel_order_"))
    application.add_handler(CallbackQueryHandler(favorites_list, pattern="^favorites$"))
    application.add_handler(CallbackQueryHandler(profile_view, pattern="^profile$"))

    # Резервный обработчик текста (если нет активного диалога — например после перезапуска бота)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, checkout_text_message))

    logger.info("Бот запущен.")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
