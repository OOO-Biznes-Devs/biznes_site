"""Финансы: оплаты, балансы клиентов, комиссии партнёров, отчёты.

Деньги вносит сотрудник вручную (банка/РРО нет). Расчёты:
- стоимость отгруженного = Σ цена × (відвантажено − повернуто) по неотменённым заказам;
- баланс клиента = оплаты − возвраты денег − стоимость отгруженного
  (плюс — аванс/переплата, минус — долг, например наложка ещё не пришла);
- комиссия партнёра = Σ стоимость отгруженного × % заказа − выплаты.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    PAYMENT_CHANNELS,
    PAYMENT_KINDS,
    Customer,
    Order,
    OrderItem,
    Payment,
    Shipment,
    ShipmentItem,
)
from app.services.audit import audit
from app.services.utils import money
from app.services.workflow import Actor, WorkflowError

TZ = ZoneInfo("Europe/Kyiv")
ZERO = Decimal("0.00")


class FinanceError(WorkflowError):
    pass


def day_bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    """Календарные дни по Киеву → полуинтервал [начало, конец) в UTC-aware datetime."""
    return (
        datetime.combine(date_from, time.min, TZ),
        datetime.combine(date_to + timedelta(days=1), time.min, TZ),
    )


# ------------------------------------------------------------------ оплаты


async def add_payment(
    session: AsyncSession,
    *,
    kind: str,
    channel: str,
    amount: Decimal,
    paid_on: date,
    actor: Actor,
    order_id: int | None = None,
    customer_id: int | None = None,
    note: str = "",
    commit: bool = True,
) -> Payment:
    if kind not in PAYMENT_KINDS:
        raise FinanceError("Невідомий тип платежу")
    if channel not in PAYMENT_CHANNELS:
        raise FinanceError("Невідомий спосіб")
    amount = money(amount)
    if amount <= 0:
        raise FinanceError("Сума має бути більшою за нуль")
    if paid_on > datetime.now(TZ).date() + timedelta(days=1):
        raise FinanceError("Дата платежу в майбутньому")
    order: Order | None = None
    if order_id is not None:
        order = await session.get(Order, order_id)
        if order is None:
            raise FinanceError("Замовлення не знайдено")
    if kind == "payout":
        # Выплата комиссии — партнёру, заказ не обязателен.
        partner_id = customer_id or (order.partner_id if order else None)
        partner = await session.get(Customer, partner_id) if partner_id else None
        if partner is None or not partner.is_partner:
            raise FinanceError("Виплата комісії можлива лише партнеру")
        customer_id = partner.id
    elif order is not None:
        customer_id = order.customer_id
    if customer_id is None:
        raise FinanceError("Вкажіть замовлення або клієнта")
    payment = Payment(
        order_id=order_id,
        customer_id=customer_id,
        kind=kind,
        channel=channel,
        amount=amount,
        paid_on=paid_on,
        note=note.strip(),
        staff_id=actor.id if actor.type == "user" else None,
    )
    session.add(payment)
    await session.flush()
    audit(
        session,
        action="payment.added",
        entity="payment",
        entity_id=payment.id,
        actor_type=actor.type,
        actor_id=actor.id,
        source=actor.source,
        data={
            "order": order.number if order else None,
            "customer_id": customer_id,
            "kind": kind,
            "channel": channel,
            "amount": str(amount),
            "paid_on": paid_on.isoformat(),
        },
    )
    if commit:
        await session.commit()
    return payment


async def delete_payment(session: AsyncSession, payment_id: int, reason: str, actor: Actor) -> None:
    """Ошибочно внесённый платёж. Удаляется, но остаётся в журнале действий."""
    if not reason.strip():
        raise FinanceError("Вкажіть причину видалення")
    payment = await session.get(Payment, payment_id)
    if payment is None:
        raise FinanceError("Платіж не знайдено")
    audit(
        session,
        action="payment.deleted",
        entity="payment",
        entity_id=payment.id,
        actor_type=actor.type,
        actor_id=actor.id,
        source=actor.source,
        data={
            "reason": reason.strip(),
            "order_id": payment.order_id,
            "customer_id": payment.customer_id,
            "kind": payment.kind,
            "amount": str(payment.amount),
            "paid_on": payment.paid_on.isoformat(),
        },
    )
    await session.delete(payment)
    await session.commit()


# ------------------------------------------------------------ по заказу


@dataclass
class OrderMoney:
    total: Decimal  # сумма заказа
    shipped_value: Decimal  # отгружено минус возвращено
    returned_value: Decimal
    paid: Decimal  # оплаты + наложка − возвраты денег
    refunded: Decimal

    @property
    def due(self) -> Decimal:
        """Сколько клиент ещё должен за заказ (минус — переплата, нужно вернуть)."""
        return self.total - self.returned_value - self.paid


def _signed():
    return case((Payment.kind == "refund", -Payment.amount), else_=Payment.amount)


async def order_money(session: AsyncSession, order: Order) -> OrderMoney:
    paid = await session.scalar(
        select(func.coalesce(func.sum(_signed()), 0)).where(
            Payment.order_id == order.id, Payment.kind.in_(("payment", "cod", "refund"))
        )
    )
    refunded = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.order_id == order.id, Payment.kind == "refund")
    )
    returned = sum((i.price * i.qty_returned for i in order.items), ZERO)
    shipped = sum((i.price * (i.qty_shipped - i.qty_returned) for i in order.items), ZERO)
    return OrderMoney(
        total=order.items_total,
        shipped_value=money(shipped),
        returned_value=money(returned),
        paid=money(Decimal(paid or 0)),
        refunded=money(Decimal(refunded or 0)),
    )


# ----------------------------------------------------- клиенты и партнёры


_NET_VALUE = OrderItem.price * (OrderItem.qty_shipped - OrderItem.qty_returned)


@dataclass
class Balance:
    paid: Decimal
    shipped_value: Decimal

    @property
    def balance(self) -> Decimal:
        return self.paid - self.shipped_value


async def customer_balance(session: AsyncSession, customer_id: int) -> Balance:
    shipped = await session.scalar(
        select(func.coalesce(func.sum(_NET_VALUE), 0))
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.customer_id == customer_id, Order.status != "cancelled")
    )
    paid = await session.scalar(
        select(func.coalesce(func.sum(_signed()), 0)).where(
            Payment.customer_id == customer_id, Payment.kind.in_(("payment", "cod", "refund"))
        )
    )
    return Balance(paid=money(Decimal(paid or 0)), shipped_value=money(Decimal(shipped or 0)))


@dataclass
class Commission:
    base: Decimal  # отгружено клиентам партнёра
    accrued: Decimal
    paid_out: Decimal

    @property
    def balance(self) -> Decimal:
        return self.accrued - self.paid_out


async def partner_commission(session: AsyncSession, partner_id: int) -> Commission:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(_NET_VALUE), 0),
                func.coalesce(func.sum(_NET_VALUE * Order.partner_percent / 100), 0),
            )
            .join(Order, Order.id == OrderItem.order_id)
            .where(Order.partner_id == partner_id, Order.status != "cancelled")
        )
    ).one()
    paid_out = await session.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.customer_id == partner_id, Payment.kind == "payout"
        )
    )
    return Commission(
        base=money(Decimal(row[0])), accrued=money(Decimal(row[1])), paid_out=money(Decimal(paid_out or 0))
    )


# ------------------------------------------------------------------ отчёты


@dataclass
class SalesRow:
    sku: str
    title: str
    shipped: int
    returned: int
    amount: Decimal  # нетто: отгружено − возвращено

    @property
    def net(self) -> int:
        return self.shipped - self.returned


async def sales_report(session: AsyncSession, date_from: date, date_to: date) -> list[SalesRow]:
    """Проданные позиции за период: по дате документа отгрузки/возврата."""
    start, end = day_bounds(date_from, date_to)
    sign = case((Shipment.kind == "return", -1), else_=1)
    rows = await session.execute(
        select(
            OrderItem.sku,
            func.max(OrderItem.title),
            func.sum(case((Shipment.kind == "shipment", ShipmentItem.qty), else_=0)),
            func.sum(case((Shipment.kind == "return", ShipmentItem.qty), else_=0)),
            func.sum(sign * ShipmentItem.qty * OrderItem.price),
        )
        .select_from(ShipmentItem)
        .join(Shipment, Shipment.id == ShipmentItem.shipment_id)
        .join(OrderItem, OrderItem.id == ShipmentItem.order_item_id)
        .where(Shipment.created_at >= start, Shipment.created_at < end)
        .group_by(OrderItem.sku)
        .order_by(OrderItem.sku)
    )
    return [
        SalesRow(sku=r[0], title=r[1], shipped=int(r[2]), returned=int(r[3]), amount=money(Decimal(r[4])))
        for r in rows.all()
    ]


async def payments_summary(session: AsyncSession, date_from: date, date_to: date) -> dict[tuple[str, str], Decimal]:
    rows = await session.execute(
        select(Payment.kind, Payment.channel, func.sum(Payment.amount))
        .where(Payment.paid_on >= date_from, Payment.paid_on <= date_to)
        .group_by(Payment.kind, Payment.channel)
    )
    return {(k, c): money(Decimal(a)) for k, c, a in rows.all()}


@dataclass
class CodRow:
    order: Order
    expected: Decimal  # наложка по условиям заказа
    received: Decimal

    @property
    def missing(self) -> Decimal:
        return self.expected - self.received


async def cod_pending(session: AsyncSession, limit: int = 200) -> list[CodRow]:
    """Отправленные заказы с наложенным платежом, по которым деньги ещё не внесены."""
    received = (
        select(Payment.order_id, func.sum(Payment.amount).label("amt"))
        .where(Payment.kind == "cod")
        .group_by(Payment.order_id)
        .subquery()
    )
    rows = await session.execute(
        select(Order, func.coalesce(received.c.amt, 0))
        .outerjoin(received, received.c.order_id == Order.id)
        .where(
            Order.payment_method.in_(("cod", "advance")),
            Order.status.in_(("paid", "shipped")),
            Order.id.in_(select(OrderItem.order_id).where(OrderItem.qty_shipped > 0)),
        )
        .order_by(Order.id)
        .limit(limit)
    )
    result = []
    for order, amt in rows.all():
        returned = sum((i.price * i.qty_returned for i in order.items), ZERO)
        expected = max(order.cod_amount - returned, ZERO)
        got = money(Decimal(amt))
        if got < expected:
            result.append(CodRow(order=order, expected=money(expected), received=got))
    return result
