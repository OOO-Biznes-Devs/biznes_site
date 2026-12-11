"""Отправка очереди notification в Telegram и отправка/обновление карточек."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.bots.cards import BotName, keyboard, order_text
from app.models import Notification, Order, TgMessage
from app.services.labels import download_name, label_file, packing_text

log = logging.getLogger("bots.outbox")

MAX_ATTEMPTS = 10


class Messenger(Protocol):
    """То, что нужно от aiogram.Bot (в тестах подменяется)."""

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any: ...

    async def edit_message_text(self, text: str, chat_id: int, message_id: int, **kwargs: Any) -> Any: ...

    async def send_document(self, chat_id: int, document: Any, **kwargs: Any) -> Any: ...


CAPTION_LIMIT = 1024


async def send_label(bot: Messenger, chat_id: int, order: Order, updated: bool) -> None:
    """Кладовщику: файл наклейки с подписью «Наліпка S-… · ТТН …» и список «що пакувати»."""
    text = packing_text(order, updated)
    path = label_file(order)
    if path is None:
        await bot.send_message(chat_id, text + "\n\n⚠️ Файл наліпки ще не додано.")
        return
    doc = FSInputFile(path, filename=download_name(order))
    if len(text) <= CAPTION_LIMIT:
        await bot.send_document(chat_id, doc, caption=text)
    else:  # длинный заказ: подпись короткая, список — отдельным сообщением
        await bot.send_document(chat_id, doc, caption=text.split("\n", 1)[0])
        await bot.send_message(chat_id, text)


async def send_card(
    session: AsyncSession, bot: Messenger, bot_name: BotName, chat_id: int, order: Order, header: str
) -> None:
    """Отправить карточку и запомнить её, чтобы потом обновлять (коммит — на вызывающем)."""
    msg = await bot.send_message(chat_id, order_text(order, bot_name, header), reply_markup=keyboard(order, bot_name))
    session.add(TgMessage(bot=bot_name, order_id=order.id, chat_id=chat_id, message_id=msg.message_id, header=header))


async def refresh_cards(session: AsyncSession, bot: Messenger, bot_name: BotName, order: Order) -> None:
    messages = (
        await session.scalars(select(TgMessage).where(TgMessage.order_id == order.id, TgMessage.bot == bot_name))
    ).all()
    for m in messages:
        try:
            await bot.edit_message_text(
                text=order_text(order, bot_name, m.header),
                chat_id=m.chat_id,
                message_id=m.message_id,
                reply_markup=keyboard(order, bot_name),
            )
        except TelegramBadRequest as exc:
            # «message is not modified», сообщение удалено и т.п. — не повод повторять
            log.info("refresh skipped for %s/%s: %s", m.chat_id, m.message_id, exc.message)


async def _handle(session: AsyncSession, n: Notification, bot: Messenger, chat_ids: list[int]) -> None:
    order = await session.get(Order, n.order_id) if n.order_id else None
    if n.kind in ("order_card", "refresh", "label") and order is None:
        return  # заказ удалён — нечего слать
    if n.kind == "refresh":
        assert order is not None
        await refresh_cards(session, bot, n.bot, order)  # type: ignore[arg-type]
        return
    done: list[int] = list(n.payload.get("done", []))
    for chat_id in chat_ids:
        if chat_id in done:
            continue
        try:
            if n.kind == "order_card":
                assert order is not None
                await send_card(session, bot, n.bot, chat_id, order, n.payload.get("header", ""))  # type: ignore[arg-type]
            elif n.kind == "label":
                assert order is not None
                await send_label(bot, chat_id, order, bool(n.payload.get("updated")))
            elif n.kind == "text":
                await bot.send_message(chat_id, n.payload.get("text", ""))
            else:
                raise ValueError(f"unknown notification kind {n.kind}")
        except TelegramForbiddenError:
            # сотрудник не нажал /start или заблокировал бота — остальным всё равно отправляем
            log.warning("chat %s blocked the %s bot", chat_id, n.bot)
        done.append(chat_id)
        n.payload = {**n.payload, "done": done}
        await session.flush()


async def process_outbox(
    session: AsyncSession, bots: dict[str, Messenger], chat_ids: dict[str, list[int]], batch: int = 20
) -> int:
    """Отправляет ожидающие сообщения для настроенных ботов. Возвращает число отправленных."""
    if not bots:
        return 0
    now = datetime.now(UTC)
    rows = (
        await session.scalars(
            select(Notification)
            .where(
                Notification.status == "pending",
                Notification.next_attempt_at <= now,
                Notification.bot.in_(list(bots)),
            )
            .order_by(Notification.id)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
    ).all()
    sent = 0
    for n in rows:
        try:
            await _handle(session, n, bots[n.bot], chat_ids.get(n.bot, []))
            n.status = "sent"
            n.sent_at = datetime.now(UTC)
            sent += 1
        except Exception as exc:  # сеть, лимиты Telegram — повторим позже
            n.attempts += 1
            n.last_error = f"{exc.__class__.__name__}: {exc}"[:1000]
            n.next_attempt_at = datetime.now(UTC) + timedelta(seconds=min(5 * 2**n.attempts, 3600))
            if n.attempts >= MAX_ATTEMPTS:
                n.status = "failed"
            log.warning("notification %s failed (%s): %s", n.id, n.attempts, n.last_error)
        await session.commit()
    return sent
