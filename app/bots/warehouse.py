"""Бот кладовщика: оплаченные заказы на сборку, «Зібрано», «Немає в наявності»."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from app.bots.cards import OrderCb, short_line
from app.bots.common import load_order, redraw
from app.bots.sender import send_card
from app.db import SessionLocal
from app.models import Order
from app.services import workflow
from app.services.workflow import WorkflowError

router = Router(name="warehouse")
BOT = "warehouse"

HELP = (
    "👋 Бот складу.\n\n"
    "Сюди приходять замовлення після підтвердження оплати менеджером.\n"
    "📦 Зібрано — замовлення зібране й готове до відправки\n"
    "⚠️ Немає в наявності — оберіть позицію, менеджер отримає повідомлення\n\n"
    "/orders — замовлення, які треба зібрати"
)


@router.message(CommandStart())
@router.message(Command("help"))
async def start(message: Message) -> None:
    await message.answer(HELP)


@router.message(Command("orders"))
async def orders(message: Message) -> None:
    async with SessionLocal() as session:
        rows = (
            await session.scalars(
                select(Order).where(Order.status == "paid", Order.assembled_at.is_(None)).order_by(Order.id)
            )
        ).all()
    if not rows:
        await message.answer("Немає замовлень до збирання 🎉")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=short_line(o)[:60], callback_data=OrderCb(action="open", order_id=o.id).pack())]
            for o in rows
        ]
    )
    await message.answer("До збирання:", reply_markup=kb)


@router.callback_query(OrderCb.filter(F.action == "open"))
async def open_card(callback: CallbackQuery, callback_data: OrderCb) -> None:
    async with SessionLocal() as session:
        order = await session.get(Order, callback_data.order_id)
        if order is None or order.status not in ("paid", "shipped") or callback.message is None:
            await callback.answer("Замовлення недоступне", show_alert=True)
            return
        await send_card(session, callback.bot, BOT, callback.message.chat.id, order, "📦 Зібрати замовлення")  # type: ignore[arg-type]
        await session.commit()
    await callback.answer()


@router.callback_query(OrderCb.filter(F.action.in_({"missing", "back"})))
async def switch_mode(callback: CallbackQuery, callback_data: OrderCb) -> None:
    order = await load_order(callback_data.order_id)
    if order is None:
        await callback.answer("Замовлення не знайдено", show_alert=True)
        return
    await redraw(callback, order, BOT, "missing" if callback_data.action == "missing" else "default")
    await callback.answer()


@router.callback_query(OrderCb.filter(F.action.in_({"done", "miss_item"})))
async def act(callback: CallbackQuery, callback_data: OrderCb) -> None:
    staff_id = callback.from_user.id
    async with SessionLocal() as session:
        try:
            if callback_data.action == "done":
                await workflow.mark_assembled(session, callback_data.order_id, staff_id)
                note = "Позначено як зібране. Менеджер отримав повідомлення."
            else:
                await workflow.report_missing(session, callback_data.order_id, callback_data.item_id, staff_id)
                note = "Менеджер отримав повідомлення про відсутність."
        except WorkflowError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
    fresh = await load_order(callback_data.order_id)
    if fresh:
        await redraw(callback, fresh, BOT)
    await callback.answer(note)
