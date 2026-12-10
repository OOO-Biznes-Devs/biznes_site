"""Действия сотрудников над заказом (из ботов и из CRM) и автоотмена.

Каждое действие:
- блокирует строку заказа (SELECT … FOR UPDATE) — два нажатия одновременно не сломают статус;
- проверяет, что переход разрешён;
- пишет audit_log;
- ставит в очередь обновление карточек и сообщения другому боту;
- коммитит.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CANCELLABLE_STATUSES, Order, OrderItem, Stock
from app.services.audit import audit
from app.services.notify import enqueue
from app.services.orders import format_order_number
from app.services.utils import InvalidPhone, normalize_phone


class WorkflowError(Exception):
    """Действие невозможно; текст показывается сотруднику."""


@dataclass(frozen=True)
class Actor:
    """Кто выполняет действие.

    type: staff — Telegram ID из бота; user — сотрудник CRM (staff.id); system — фоновые задачи.
    """

    type: str
    id: int | None
    source: str

    @property
    def tg_id(self) -> int | None:
        return self.id if self.type == "staff" else None


SYSTEM = Actor("system", None, "worker")


def as_actor(who: int | Actor | None, source: str) -> Actor:
    """Боты передают Telegram ID числом, CRM — готовый Actor."""
    if isinstance(who, Actor):
        return who
    if who is None:
        return SYSTEM
    return Actor("staff", who, source)


def _audit(session: AsyncSession, actor: Actor, action: str, order: Order, data: dict | None = None) -> None:
    audit(
        session,
        action=action,
        entity="order",
        entity_id=order.id,
        actor_type=actor.type,
        actor_id=actor.id,
        source=actor.source,
        data=data,
    )


async def lock_order(session: AsyncSession, order_id: int) -> Order:
    order = await session.scalar(
        select(Order).where(Order.id == order_id).with_for_update().execution_options(populate_existing=True)
    )
    if order is None:
        raise WorkflowError("Замовлення не знайдено")
    return order


def refresh_cards(session: AsyncSession, order: Order) -> None:
    enqueue(session, "manager", "refresh", order.id)
    enqueue(session, "warehouse", "refresh", order.id)


async def confirm_order(session: AsyncSession, order_id: int, staff_id: int | Actor) -> Order:
    """Менеджер связался с клиентом: «Створений» → «Підтверджене (чекає сплату)»."""
    try:
        order = await lock_order(session, order_id)
        if order.status != "created":
            raise WorkflowError(f"Не можна підтвердити: статус «{order.status_label}»")
        order.status = "confirmed"
        order.confirmed_at = datetime.now(UTC)
        _audit(session, as_actor(staff_id, "bot_manager"), "order.confirmed", order)
        refresh_cards(session, order)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def confirm_payment(session: AsyncSession, order_id: int, staff_id: int | Actor) -> Order:
    """Оплата получена (или наложка согласована) → «Оплачене», заказ уходит кладовщику.

    После этого заказ отменить нельзя. На этапе «Нова Пошта» здесь же
    будет ставиться задача на создание ТТН.
    """
    actor = as_actor(staff_id, "bot_manager")
    try:
        order = await lock_order(session, order_id)
        if order.status not in CANCELLABLE_STATUSES:
            raise WorkflowError(f"Оплату вже підтверджено або замовлення закрите: «{order.status_label}»")
        now = datetime.now(UTC)
        if order.confirmed_at is None:
            order.confirmed_at = now
        order.status = "paid"
        order.payment_confirmed_at = now
        order.payment_confirmed_by = actor.tg_id
        _audit(
            session,
            actor,
            "order.payment_confirmed",
            order,
            {"payment_method": order.payment_method, "total": str(order.items_total)},
        )
        enqueue(session, "manager", "refresh", order.id)
        enqueue(session, "warehouse", "order_card", order.id, header="📦 Зібрати замовлення")
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def release_reserve(session: AsyncSession, order: Order) -> None:
    items = [i for i in order.items if i.qty_reserved > 0]
    if not items:
        return
    stocks = {
        s.variant_id: s
        for s in (
            await session.scalars(
                select(Stock)
                .where(Stock.variant_id.in_([i.variant_id for i in items]))
                .order_by(Stock.variant_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
    }
    for item in items:
        stock = stocks.get(item.variant_id)
        if stock is not None:
            stock.reserved = max(stock.reserved - item.qty_reserved, 0)
        item.qty_reserved = 0


async def cancel_order(
    session: AsyncSession, order_id: int, staff_id: int | Actor | None, reason: str, *, commit: bool = True
) -> Order:
    """Отмена до подтверждения оплаты; резерв снимается. После оплаты — запрещено."""
    try:
        order = await lock_order(session, order_id)
        if order.status not in CANCELLABLE_STATUSES:
            raise WorkflowError(f"Замовлення не можна скасувати: «{order.status_label}»")
        await release_reserve(session, order)
        order.status = "cancelled"
        order.cancelled_at = datetime.now(UTC)
        order.cancel_reason = reason
        _audit(session, as_actor(staff_id, "bot_manager"), "order.cancelled", order, {"reason": reason})
        enqueue(session, "manager", "refresh", order.id)
        if commit:
            await session.commit()
        return order
    except Exception:
        if commit:
            await session.rollback()
        raise


async def auto_cancel_expired(session: AsyncSession, now: datetime | None = None) -> list[str]:
    """Отменяет неоплаченные заказы с истёкшим сроком. Возвращает номера."""
    now = now or datetime.now(UTC)
    ids = (
        await session.scalars(
            select(Order.id).where(Order.status.in_(CANCELLABLE_STATUSES), Order.auto_cancel_at <= now)
        )
    ).all()
    cancelled: list[str] = []
    for order_id in ids:
        try:
            order = await cancel_order(session, order_id, None, "Не оплачено вчасно (автоскасування)", commit=False)
        except WorkflowError:  # статус успели поменять
            await session.rollback()
            continue
        enqueue(
            session,
            "manager",
            "text",
            order.id,
            text=f"⌛ {order.number} автоматично скасовано: не оплачено вчасно. Резерв знято.",
        )
        await session.commit()
        cancelled.append(order.number)
    return cancelled


async def mark_assembled(session: AsyncSession, order_id: int, staff_id: int | Actor) -> Order:
    """Кладовщик собрал заказ."""
    actor = as_actor(staff_id, "bot_warehouse")
    try:
        order = await lock_order(session, order_id)
        if order.status != "paid":
            raise WorkflowError(f"Збирати можна лише оплачене замовлення: «{order.status_label}»")
        if order.assembled_at is not None:
            raise WorkflowError("Замовлення вже позначено як зібране")
        order.assembled_at = datetime.now(UTC)
        order.assembled_by = actor.tg_id
        _audit(session, actor, "order.assembled", order)
        refresh_cards(session, order)
        enqueue(session, "manager", "text", order.id, text=f"✅ {order.number} зібрано на складі.")
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def report_missing(session: AsyncSession, order_id: int, item_id: int, staff_id: int | Actor) -> OrderItem:
    """Кладовщик: позиции нет в наличии → сообщение менеджеру."""
    try:
        order = await lock_order(session, order_id)
        item = next((i for i in order.items if i.id == item_id), None)
        if item is None:
            raise WorkflowError("Позицію не знайдено")
        if order.assembled_at is not None:
            raise WorkflowError("Замовлення вже зібране")
        item.missing_reported_at = datetime.now(UTC)
        _audit(
            session,
            as_actor(staff_id, "bot_warehouse"),
            "order.item_missing",
            order,
            {"sku": item.sku, "qty": item.qty_ordered},
        )
        enqueue(
            session,
            "manager",
            "text",
            order.id,
            text=f"⚠️ {order.number}: на складі немає «{item.title}» ({item.qty_ordered} шт). "
            f"Зв'яжіться з клієнтом {order.full_name}, {order.recipient_phone}.",
        )
        refresh_cards(session, order)
        await session.commit()
        return item
    except Exception:
        await session.rollback()
        raise


_NUMBER_RE = re.compile(r"^(?:[A-Za-zА-Яа-яІіЇїЄє]{1,3}-?)?(\d{1,9})$")


async def find_orders(session: AsyncSession, query: str, limit: int = 10) -> list[Order]:
    """Поиск по номеру (S-001391, 1391) или телефону клиента (любой формат)."""
    q = query.strip()
    conds = []
    m = _NUMBER_RE.match(q.replace(" ", ""))
    if m and len(m.group(1)) <= 7:
        conds.append(Order.number == format_order_number(int(m.group(1))))
        conds.append(Order.number == q.upper().replace(" ", ""))
    try:
        conds.append(Order.recipient_phone == normalize_phone(q))
    except InvalidPhone:
        pass
    if not conds:
        return []
    rows = await session.scalars(select(Order).where(or_(*conds)).order_by(Order.id.desc()).limit(limit))
    return list(rows.all())


async def active_orders(session: AsyncSession, limit: int = 30) -> list[Order]:
    rows = await session.scalars(
        select(Order)
        .where(or_(Order.status.in_(CANCELLABLE_STATUSES), (Order.status == "paid") & Order.assembled_at.is_(None)))
        .order_by(Order.id)
        .limit(limit)
    )
    return list(rows.all())
