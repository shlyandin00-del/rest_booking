import asyncio
import os
import html
import logging
import re
from datetime import date, datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

import database as db
TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = 8293060887

TIME_SLOTS = ["12:00", "14:00", "16:00", "18:00", "20:00"]
DAYS_AHEAD = 7
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

BTN_BOOK = "📅 Забронировать столик"
BTN_MY = "📋 Мои брони"
BTN_CANCEL = "❌ Отменить бронь"
BTN_MENU = "🍽️ Меню"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)

router = Router()


class Registration(StatesGroup):
    name = State()
    phone = State()


class Booking(StatesGroup):
    date = State()
    time = State()
    guests = State()
    table = State()
    confirm = State()


def fmt_date(iso: str) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%Y")


def slot_passed(date_str: str, slot: str) -> bool:
    if date_str != date.today().isoformat():
        return False
    slot_time = datetime.strptime(slot, "%H:%M").time()
    return slot_time <= datetime.now().time()


def free_slots(date_str: str) -> list[str]:
    return [s for s in TIME_SLOTS if not slot_passed(date_str, s)]


def valid_date(date_str: str) -> bool:
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return False
    today = date.today()
    return today <= d <= today + timedelta(days=DAYS_AHEAD - 1)


def normalize_phone(raw: str) -> str | None:
    cleaned = re.sub(r"[\s\-()]", "", raw or "")
    if re.fullmatch(r"\+?\d{10,15}", cleaned):
        return cleaned
    return None


async def safe_edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None):
    if not isinstance(cb.message, Message):
        return
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            logger.warning("Не удалось отредактировать сообщение: %s", e)


def main_menu_kb() -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardBuilder()
    kb.button(text=BTN_BOOK)
    kb.button(text=BTN_MENU)
    kb.button(text=BTN_MY)
    kb.button(text=BTN_CANCEL)
    kb.adjust(2, 2)
    return kb.as_markup(resize_keyboard=True)


def phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Отправить мой номер", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def dates_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    today = date.today()
    for i in range(DAYS_AHEAD):
        d = today + timedelta(days=i)
        if i == 0:
            prefix = "Сегодня"
        elif i == 1:
            prefix = "Завтра"
        else:
            prefix = WEEKDAYS[d.weekday()].capitalize()
        kb.button(text=f"{prefix} ({d.strftime('%d.%m')})", callback_data=f"date:{d.isoformat()}")
    kb.adjust(2)
    kb.row(*InlineKeyboardBuilder().button(text="🚫 Отмена", callback_data="booking_cancel").buttons)
    return kb.as_markup()


def times_kb(date_str: str) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for slot in free_slots(date_str):
        kb.button(text=f"🕒 {slot}", callback_data=f"time:{slot}")
    kb.adjust(3)
    kb.row(*InlineKeyboardBuilder().button(text="⬅️ Назад", callback_data="back_dates").buttons)
    kb.row(*InlineKeyboardBuilder().button(text="🚫 Отмена", callback_data="booking_cancel").buttons)
    return kb.as_markup()


def guests_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Назад", callback_data="back_times")
    kb.button(text="🚫 Отмена", callback_data="booking_cancel")
    kb.adjust(2)
    return kb.as_markup()


def tables_kb(tables: list[dict]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for t in tables:
        kb.button(
            text=f"Стол №{t['table_number']} • {t['zone']} • до {t['capacity']} мест",
            callback_data=f"table:{t['table_id']}",
        )
    kb.adjust(1)
    kb.row(*InlineKeyboardBuilder().button(text="⬅️ Назад", callback_data="back_times").buttons)
    kb.row(*InlineKeyboardBuilder().button(text="🚫 Отмена", callback_data="booking_cancel").buttons)
    return kb.as_markup()


def confirm_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data="confirm")
    kb.button(text="⬅️ Назад", callback_data="back_tables")
    kb.button(text="🚫 Отмена", callback_data="booking_cancel")
    kb.adjust(1, 2)
    return kb.as_markup()


def _extract_booking_id(text: str | None) -> int | None:
    if not text:
        return None
    parts = text.strip().split(maxsplit=1)
    if len(parts) < 2:
        return None
    payload = parts[1].strip()
    if payload.startswith("booking_"):
        raw_id = payload.removeprefix("booking_").strip()
        if raw_id.isdigit():
            return int(raw_id)
    return None


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    booking_id = _extract_booking_id(message.text)

    try:
        user = await db.get_user(message.from_user.id)
        booking = None
        if booking_id is not None:
            booking = await db.attach_user_to_booking(booking_id, message.from_user.id)
    except Exception:
        logger.exception("Ошибка БД при /start")
        await message.answer("⚠️ Ошибка базы данных. Попробуйте позже.")
        return

    if booking:
        guest_name = html.escape(str(booking.get("guest_name") or (user or {}).get("full_name") or "Гость"))
        b_id = html.escape(str(booking["id"]))
        b_date = html.escape(str(booking.get("booking_date") or ""))
        b_time = html.escape(str(booking.get("booking_time") or ""))
        b_guests = html.escape(str(booking.get("guests") or ""))

        await message.answer(
            f"✅ <b>У вас уже есть активная бронь #{b_id}</b>, {guest_name}!\n"
            f"📅 Дата и время: <b>{b_date}</b> в <b>{b_time}</b>\n"
            f"👥 Гостей: <b>{b_guests}</b>\n\n"
            "Вы можете посмотреть детали в «Моих бронях» или оформить ещё одну бронь через меню ниже.",
            reply_markup=main_menu_kb(),
        )
        return

    if user:
        await message.answer(
            f"👋 С возвращением, <b>{html.escape(user['full_name'])}</b>!\n"
            "Выберите действие в меню ниже.",
            reply_markup=main_menu_kb(),
        )
    else:
        await state.set_state(Registration.name)
        await message.answer(
            "🍽️ Добро пожаловать в бот бронирования столиков!\n\n"
            "Давайте познакомимся. Как вас зовут? (введите имя)",
            reply_markup=ReplyKeyboardBuilder().as_markup(remove_keyboard=True),
        )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    current = await state.get_state()
    await state.clear()
    if current is None:
        await message.answer("Нечего отменять.", reply_markup=main_menu_kb())
    elif current.startswith("Registration"):
        await message.answer("Регистрация прервана. Отправьте /start, чтобы начать заново.")
    else:
        await message.answer("Действие отменено.", reply_markup=main_menu_kb())


@router.message(Registration.name, F.text)
async def reg_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if name.startswith("/") or not (2 <= len(name) <= 100):
        await message.answer("❗ Введите корректное имя (от 2 до 100 символов).")
        return
    await state.update_data(full_name=name)
    await state.set_state(Registration.phone)
    await message.answer(
        "📞 Теперь отправьте номер телефона: нажмите кнопку ниже или введите вручную "
        "(например, +79991234567).",
        reply_markup=phone_kb(),
    )


@router.message(Registration.name)
async def reg_name_invalid(message: Message):
    await message.answer("❗ Пожалуйста, отправьте имя текстом.")


@router.message(Registration.phone, F.contact | F.text)
async def reg_phone(message: Message, state: FSMContext):
    raw = message.contact.phone_number if message.contact else message.text
    phone = normalize_phone(raw)
    if not phone:
        await message.answer(
            "❗ Некорректный номер. Введите от 10 до 15 цифр, например: +79991234567"
        )
        return
    data = await state.get_data()
    try:
        await db.add_user(message.from_user.id, data["full_name"], phone)
    except Exception:
        logger.exception("Ошибка сохранения пользователя")
        await message.answer("⚠️ Не удалось сохранить данные. Попробуйте ещё раз.")
        return
    await state.clear()
    await message.answer(
        "✅ Регистрация завершена! Теперь вы можете бронировать столики.",
        reply_markup=main_menu_kb(),
    )


@router.message(Registration.phone)
async def reg_phone_invalid(message: Message):
    await message.answer("❗ Отправьте номер телефона текстом или кнопкой.")


async def require_user(message: Message) -> bool:
    try:
        user = await db.get_user(message.from_user.id)
    except Exception:
        logger.exception("Ошибка БД при проверке пользователя")
        await message.answer("⚠️ Ошибка базы данных. Попробуйте позже.")
        return False
    if not user:
        await message.answer("Сначала нужно зарегистрироваться. Отправьте /start")
        return False
    return True


@router.message(F.text == BTN_BOOK)
async def menu_book(message: Message, state: FSMContext):
    await state.clear()
    if not await require_user(message):
        return
    await state.set_state(Booking.date)
    await message.answer("📅 Выберите дату:", reply_markup=dates_kb())


@router.message(F.text == BTN_MY)
async def menu_my_bookings(message: Message, state: FSMContext):
    await state.clear()
    if not await require_user(message):
        return
    try:
        bookings = await db.get_user_bookings(message.from_user.id)
    except Exception:
        logger.exception("Ошибка получения броней")
        await message.answer("⚠️ Не удалось получить список броней.")
        return
    if not bookings:
        await message.answer("У вас нет активных броней.", reply_markup=main_menu_kb())
        return
    lines = ["📋 <b>Ваши активные брони:</b>\n"]
    for b in bookings:
        lines.append(
            f"🔹 <b>№{b['booking_id']}</b> — {fmt_date(b['booking_date'])} в {b['time_slot']}\n"
            f"    Стол №{b['table_number']} ({b['zone']}), гостей: {b['guests_count']}"
        )
    await message.answer("\n".join(lines), reply_markup=main_menu_kb())


@router.message(F.text == BTN_CANCEL)
async def menu_cancel_booking(message: Message, state: FSMContext):
    await state.clear()
    if not await require_user(message):
        return
    try:
        bookings = await db.get_user_bookings(message.from_user.id)
    except Exception:
        logger.exception("Ошибка получения броней")
        await message.answer("⚠️ Не удалось получить список броней.")
        return
    if not bookings:
        await message.answer("У вас нет активных броней для отмены.", reply_markup=main_menu_kb())
        return
    kb = InlineKeyboardBuilder()
    for b in bookings:
        kb.button(
            text=f"{fmt_date(b['booking_date'])} {b['time_slot']} • Стол №{b['table_number']}",
            callback_data=f"cancel:{b['booking_id']}",
        )
    kb.adjust(1)
    await message.answer("❌ Выберите бронь, которую хотите отменить:", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("cancel:"))
async def cb_cancel_booking(cb: CallbackQuery):
    try:
        booking_id = int(cb.data.split(":", 1)[1])
        ok = await db.cancel_booking(booking_id, cb.from_user.id)
    except ValueError:
        await cb.answer("Некорректные данные.", show_alert=True)
        return
    except Exception:
        logger.exception("Ошибка отмены брони")
        await cb.answer("⚠️ Ошибка при отмене брони.", show_alert=True)
        return
    if ok:
        await safe_edit(cb, f"✅ Бронь №{booking_id} отменена.")
        await cb.answer("Бронь отменена")
    else:
        await safe_edit(cb, "Эта бронь уже отменена или не найдена.")
        await cb.answer()


@router.callback_query(F.data == "booking_cancel")
async def cb_booking_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(cb, "🚫 Бронирование отменено.")
    await cb.answer()


@router.callback_query(Booking.date, F.data.startswith("date:"))
async def cb_choose_date(cb: CallbackQuery, state: FSMContext):
    date_str = cb.data.split(":", 1)[1]
    if not valid_date(date_str):
        await cb.answer("Эта дата недоступна для бронирования.", show_alert=True)
        return
    if not free_slots(date_str):
        await cb.answer("На сегодня свободного времени уже нет. Выберите другую дату.", show_alert=True)
        return
    await state.update_data(date=date_str)
    await state.set_state(Booking.time)
    await safe_edit(cb, f"📅 Дата: <b>{fmt_date(date_str)}</b>\n\n🕒 Выберите время:", times_kb(date_str))
    await cb.answer()


@router.callback_query(F.data == "back_dates")
async def cb_back_dates(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Booking.date)
    await safe_edit(cb, "📅 Выберите дату:", dates_kb())
    await cb.answer()


@router.callback_query(Booking.time, F.data.startswith("time:"))
async def cb_choose_time(cb: CallbackQuery, state: FSMContext):
    slot = cb.data.split(":", 1)[1]
    data = await state.get_data()
    date_str = data.get("date")
    if slot not in TIME_SLOTS or not date_str or slot_passed(date_str, slot):
        await cb.answer("Это время недоступно.", show_alert=True)
        return
    try:
        max_cap = await db.get_max_capacity()
    except Exception:
        logger.exception("Ошибка БД")
        await cb.answer("⚠️ Ошибка базы данных.", show_alert=True)
        return
    await state.update_data(time=slot, max_cap=max_cap)
    await state.set_state(Booking.guests)
    await safe_edit(
        cb,
        f"📅 Дата: <b>{fmt_date(date_str)}</b>\n🕒 Время: <b>{slot}</b>\n\n"
        f"👥 Введите количество гостей (от 1 до {max_cap}):",
        guests_kb(),
    )
    await cb.answer()


@router.callback_query(F.data == "back_times")
async def cb_back_times(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    date_str = data.get("date")
    if not date_str:
        await state.clear()
        await safe_edit(cb, "Сессия устарела. Начните заново через меню.")
        await cb.answer()
        return
    await state.set_state(Booking.time)
    await safe_edit(cb, f"📅 Дата: <b>{fmt_date(date_str)}</b>\n\n🕒 Выберите время:", times_kb(date_str))
    await cb.answer()


@router.message(Booking.guests, F.text)
async def msg_guests(message: Message, state: FSMContext):
    data = await state.get_data()
    max_cap = data.get("max_cap", 1)
    text = message.text.strip()
    if not text.isdigit() or not (1 <= int(text) <= max_cap):
        await message.answer(f"❗ Введите число гостей от 1 до {max_cap}.")
        return
    guests = int(text)
    await state.update_data(guests=guests)

    try:
        tables = await db.get_available_tables(data["date"], data["time"], guests)
    except Exception:
        logger.exception("Ошибка поиска столиков")
        await message.answer("⚠️ Не удалось получить список столиков. Попробуйте позже.")
        return

    if not tables:
        await state.set_state(Booking.time)
        await message.answer(
            f"😔 На {fmt_date(data['date'])} в {data['time']} нет свободных столиков "
            f"для {guests} гостей.\nВыберите другое время:",
            reply_markup=times_kb(data["date"]),
        )
        return

    await state.set_state(Booking.table)
    await message.answer(
        f"📅 {fmt_date(data['date'])} • 🕒 {data['time']} • 👥 {guests}\n\n"
        "🪑 Свободные столики:",
        reply_markup=tables_kb(tables),
    )


@router.message(Booking.guests)
async def msg_guests_invalid(message: Message):
    await message.answer("❗ Введите количество гостей числом.")


@router.callback_query(Booking.table, F.data.startswith("table:"))
async def cb_choose_table(cb: CallbackQuery, state: FSMContext):
    try:
        table_id = int(cb.data.split(":", 1)[1])
        table = await db.get_table(table_id)
    except ValueError:
        await cb.answer("Некорректные данные.", show_alert=True)
        return
    except Exception:
        logger.exception("Ошибка БД")
        await cb.answer("⚠️ Ошибка базы данных.", show_alert=True)
        return

    data = await state.get_data()
    if not table or table["capacity"] < data.get("guests", 0):
        await cb.answer("Этот столик недоступен.", show_alert=True)
        return

    await state.update_data(table_id=table_id)
    await state.set_state(Booking.confirm)
    await safe_edit(
        cb,
        "📝 <b>Проверьте данные брони:</b>\n\n"
        f"📅 Дата: <b>{fmt_date(data['date'])}</b>\n"
        f"🕒 Время: <b>{data['time']}</b>\n"
        f"👥 Гостей: <b>{data['guests']}</b>\n"
        f"🪑 Стол №{table['table_number']} ({table['zone']}, до {table['capacity']} мест)\n\n"
        "Подтверждаете бронь?",
        confirm_kb(),
    )
    await cb.answer()


@router.callback_query(Booking.confirm, F.data == "back_tables")
async def cb_back_tables(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    try:
        tables = await db.get_available_tables(data["date"], data["time"], data["guests"])
    except Exception:
        logger.exception("Ошибка поиска столиков")
        await cb.answer("⚠️ Ошибка базы данных.", show_alert=True)
        return
    if not tables:
        await state.set_state(Booking.time)
        await safe_edit(cb, "😔 Свободных столиков не осталось. Выберите другое время:", times_kb(data["date"]))
        await cb.answer()
        return
    await state.set_state(Booking.table)
    await safe_edit(
        cb,
        f"📅 {fmt_date(data['date'])} • 🕒 {data['time']} • 👥 {data['guests']}\n\n🪑 Свободные столики:",
        tables_kb(tables),
    )
    await cb.answer()


@router.callback_query(Booking.confirm, F.data == "confirm")
async def cb_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    required = ("date", "time", "guests", "table_id")
    if not all(k in data for k in required):
        await state.clear()
        await safe_edit(cb, "Сессия устарела. Начните бронирование заново.")
        await cb.answer()
        return

    if slot_passed(data["date"], data["time"]):
        await state.set_state(Booking.time)
        await safe_edit(cb, "⏰ Это время уже прошло. Выберите другое:", times_kb(data["date"]))
        await cb.answer()
        return

    try:
        booking_id = await db.create_booking(
            user_id=cb.from_user.id,
            table_id=data["table_id"],
            booking_date=data["date"],
            time_slot=data["time"],
            guests_count=data["guests"],
        )
        table = await db.get_table(data["table_id"])
    except db.BookingError as e:
        await state.set_state(Booking.time)
        await safe_edit(cb, f"⚠️ {e}\n\nВыберите время заново:", times_kb(data["date"]))
        await cb.answer()
        return
    except Exception:
        logger.exception("Ошибка создания брони")
        await cb.answer("⚠️ Не удалось создать бронь. Попробуйте позже.", show_alert=True)
        return

    await state.clear()
    await safe_edit(
        cb,
        f"🎉 <b>Бронь №{booking_id} подтверждена!</b>\n\n"
        f"📅 {fmt_date(data['date'])} в {data['time']}\n"
        f"🪑 Стол №{table['table_number']} ({table['zone']})\n"
        f"👥 Гостей: {data['guests']}\n\n"
        "Ждём вас! Посмотреть или отменить бронь можно в меню.",
    )
    await cb.answer("Бронь создана!")


@router.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    await state.clear()
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ У вас нет доступа к этой команде.")
        return
    today = date.today().isoformat()
    try:
        bookings = await db.get_active_bookings_by_date(today)
    except Exception:
        logger.exception("Ошибка получения броней для админа")
        await message.answer("⚠️ Не удалось получить брони.")
        return

    if not bookings:
        await message.answer(f"📋 На сегодня ({fmt_date(today)}) активных броней нет.")
        return

    header = f"📋 <b>Активные брони на сегодня ({fmt_date(today)}):</b> {len(bookings)}\n"
    blocks = [
        f"\n🕒 <b>{b['time_slot']}</b> • Стол №{b['table_number']} ({html.escape(b['zone'])})\n"
        f"👤 {html.escape(b['full_name'])} • 📞 {html.escape(b['phone'])}\n"
        f"👥 Гостей: {b['guests_count']} • бронь №{b['booking_id']}"
        for b in bookings
    ]

    chunk = header
    for block in blocks:
        if len(chunk) + len(block) > 3800:
            await message.answer(chunk)
            chunk = ""
        chunk += block
    if chunk:
        await message.answer(chunk)

def menu_categories_kb(categories: list[str]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for cat in categories:
        kb.button(text=cat, callback_data=f"menu_cat:{cat}")
    kb.adjust(2)
    return kb.as_markup()


@router.message(F.text == BTN_MENU)
async def menu_show_categories(message: Message, state: FSMContext):
    await state.clear()
    try:
        categories = await db.get_menu_categories()
    except Exception:
        logger.exception("Ошибка загрузки категорий меню")
        await message.answer("⚠️ Не удалось загрузить меню. Попробуйте позже.")
        return

    if not categories:
        await message.answer("Меню пока не заполнено.", reply_markup=main_menu_kb())
        return

    await message.answer(
        "🍽️ <b>Меню ресторана</b>\nВыберите раздел:",
        reply_markup=menu_categories_kb(categories),
    )


@router.callback_query(F.data == "menu_cats")
async def cb_menu_categories(cb: CallbackQuery):
    try:
        categories = await db.get_menu_categories()
    except Exception:
        logger.exception("Ошибка загрузки категорий меню")
        await cb.answer("⚠️ Не удалось загрузить меню.", show_alert=True)
        return

    await safe_edit(cb, "🍽️ <b>Меню ресторана</b>\nВыберите раздел:", menu_categories_kb(categories))
    await cb.answer()


@router.callback_query(F.data.startswith("menu_cat:"))
async def cb_menu_category_items(cb: CallbackQuery):
    category = cb.data.split(":", 1)[1]
    try:
        items = await db.get_menu_items(category)
    except Exception:
        logger.exception("Ошибка загрузки блюд меню")
        await cb.answer("⚠️ Не удалось загрузить блюда.", show_alert=True)
        return

    if not items:
        await cb.answer("В этом разделе пока нет блюд.", show_alert=True)
        return

    lines = [f"🍽️ <b>Меню — {html.escape(category)}</b>\n"]
    for item in items:
        name = html.escape(item["name"])
        price = html.escape(str(item["price"]))
        desc = f"\n    <i>{html.escape(item['description'])}</i>" if item.get("description") else ""
        lines.append(f"• <b>{name}</b> — {price} ₽{desc}")

    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ К категориям", callback_data="menu_cats")

    await safe_edit(cb, "\n\n".join(lines), kb.as_markup())
    await cb.answer()

@router.callback_query()
async def cb_fallback(cb: CallbackQuery):
    await cb.answer("Эта кнопка устарела. Откройте меню и начните заново.", show_alert=True)


@router.message()
async def msg_fallback(message: Message):
    await message.answer("Не понимаю вас 🤔 Воспользуйтесь меню или отправьте /start.")


@router.error()
async def on_error(event: ErrorEvent):
    logger.exception("Необработанная ошибка: %s", event.exception)
    update = event.update
    try:
        if update.message:
            await update.message.answer("⚠️ Произошла непредвиденная ошибка. Попробуйте позже.")
        elif update.callback_query:
            await update.callback_query.answer("⚠️ Произошла ошибка. Попробуйте позже.", show_alert=True)
    except Exception:
        pass
    return True


async def main():
    if TOKEN == "ВСТАВЬ_ТОКЕН_СЮДА":
        raise SystemExit("❌ Укажите токен бота в переменной TOKEN в файле bot.py")

    await db.init_db(os.getenv("SUPABASE_URL", ""), os.getenv("SUPABASE_KEY", ""))

    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    logger.info("Бот запущен")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен")
