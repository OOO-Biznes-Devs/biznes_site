"""Постановка сообщений в Telegram в очередь (таблица notification)."""

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Notification

BotName = Literal["manager", "warehouse"]


def enqueue(session: AsyncSession, bot: BotName, kind: str, order_id: int | None = None, **payload: Any) -> None:
    """Добавить сообщение в очередь в текущей транзакции.

    kind: order_card (payload.header), refresh, text (payload.text), label (payload.updated) — наклейка кладовщику.
    """
    session.add(Notification(bot=bot, kind=kind, order_id=order_id, payload=payload, status="pending"))
