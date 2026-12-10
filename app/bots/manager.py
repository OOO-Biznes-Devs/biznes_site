"""Бот менеджера: новые заказы, подтверждение, оплата, отмена, поиск."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bots.cards import OrderCb, short_line
from app.bots.common import load_order, redraw
from app.bots.sender import send_card
from app.db import SessionLocal
from app.models import Order
from app.services import workflow
from app.services.workflow import WorkflowError

router = Router(name="manager")
BOT = "manager"

HELP = (
    "👋 Бот менеджера.\n\n"
    "Сюди приходять нові замовлення з сайту. Кнопки в картці:\n"
    "✅ Підтвердити — ви зв'язалися з клієнтом, чекаємо оплату\n"
    "💳 Оплату отримано — гроші на рахунку або наложку погоджено; замовлення йде на склад, "
    "скасувати його вже не можна\n"
    "❌ Скасувати — до оплати, резерв знімається\n\n"
    "Пошук: надішліть номер (S-001391 або 1391) чи телефон клієнта.\n"
    "/orders — активні замовлення"
)


def _list_keyboard(orders: list[Order]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=short_line(o)[:60], callback_data=OrderCb(action="open", order_id=o.id).pack())]
            for o in orders
        ]
    )


@router.message(CommandStart())
@router.message(Command("help"))
async def start(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("orders"))
async def orders(message: Message) -> None:
    async with SessionLocal() as session:
        rows = await workflow.active_orders(session)
    if not rows:
        await message.answer("Активних замовлень немає 🎉")
        return
    await message.answer("Активні замовлення:", reply_markup=_list_keyboard(rows))


@router.message(F.text)
async def search(message: Message) -> None:
    async with SessionLocal() as session:
        found = await workflow.find_orders(session, message.text or "")
        if not found:
            await message.answer("Нічого не знайдено. Надішліть номер замовлення або телефон.")
            return
        if len(found) == 1:
            await send_card(session, message.bot, BOT, message.chat.id, found[0], "")  # type: ignore[arg-type]
            await session.commit()
            return
    await message.answer(f"Знайдено {len(found)}:", reply_markup=_list_keyboard(found))


@router.callback_query(OrderCb.filter(F.action == "open"))
async def open_card(callback: CallbackQuery, callback_data: OrderCb) -> None:
    async with SessionLocal() as session:
        order = await session.get(Order, callback_data.order_id)
        if order is None or callback.message is None:
            await callback.answer("Замовлення не знайдено", show_alert=True)
            return
        await send_card(session, callback.bot, BOT, callback.message.chat.id, order, "")  # type: ignore[arg-type]
        await session.commit()
    await callback.answer()


@router.callback_query(OrderCb.filter(F.action.in_({"pay", "cancel", "back"})))
async def switch_mode(callback: CallbackQuery, callback_data: OrderCb) -> None:
    order = await load_order(callback_data.order_id)
    if order is None:
        await callback.answer("Замовлення не знайдено", show_alert=True)
        return
    mode = {"pay": "pay_confirm", "cancel": "cancel_confirm"}.get(callback_data.action, "default")
    await redraw(callback, order, BOT, mode)
    await callback.answer()


@router.callback_query(OrderCb.filter(F.action.in_({"confirm", "pay_yes", "cancel_yes"})))
async def act(callback: CallbackQuery, callback_data: OrderCb) -> None:
    staff_id = callback.from_user.id
    async with SessionLocal() as session:
        try:
            if callback_data.action == "confirm":
                order = await workflow.confirm_order(session, callback_data.order_id, staff_id)
                note = "Підтверджено. Надішліть клієнту реквізити, якщо потрібна оплата."
            elif callback_data.action == "pay_yes":
                order = await workflow.confirm_payment(session, callback_data.order_id, staff_id)
                note = "Оплату підтверджено. Замовлення передано на склад."
            else:
                order = await workflow.cancel_order(session, callback_data.order_id, staff_id, "Скасовано менеджером")
                note = "Замовлення скасовано, резерв знято."
        except WorkflowError as exc:
            await callback.answer(str(exc), show_alert=True)
            fresh = await load_order(callback_data.order_id)
            if fresh:
                await redraw(callback, fresh, BOT)
            return
    await redraw(callback, order, BOT)
    await callback.answer(note)
