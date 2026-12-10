"""Общее для ботов: доступ по Telegram ID и работа с карточками."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy import select

from app.bots.cards import BotName, keyboard, order_text
from app.db import SessionLocal
from app.models import Order, TgMessage


class AccessMiddleware(BaseMiddleware):
    """Пропускает только сотрудников из списка; остальным сообщает их ID (для настройки)."""

    def __init__(self, allowed_ids: list[int]):
        self.allowed = set(allowed_ids)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id not in self.allowed:
            uid = user.id if user else "?"
            text = f"⛔ Немає доступу. Ваш Telegram ID: {uid}\nПередайте його адміністратору."
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            elif isinstance(event, Message):
                await event.answer(text)
            return None
        return await handler(event, data)


async def header_of(message: Message | None, order_id: int, bot_name: BotName) -> str:
    if message is None:
        return ""
    async with SessionLocal() as session:
        tg = await session.scalar(
            select(TgMessage.header).where(
                TgMessage.order_id == order_id,
                TgMessage.bot == bot_name,
                TgMessage.chat_id == message.chat.id,
                TgMessage.message_id == message.message_id,
            )
        )
        return tg or ""


async def redraw(callback: CallbackQuery, order: Order, bot_name: BotName, mode: str = "default") -> None:
    """Перерисовать карточку, на которой нажали кнопку."""
    msg = callback.message
    if not isinstance(msg, Message):
        return
    header = await header_of(msg, order.id, bot_name)
    try:
        await msg.edit_text(order_text(order, bot_name, header), reply_markup=keyboard(order, bot_name, mode))
    except TelegramBadRequest:
        pass  # не изменилось


async def load_order(order_id: int) -> Order | None:
    async with SessionLocal() as session:
        return await session.get(Order, order_id)
