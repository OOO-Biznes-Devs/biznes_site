"""Правка заказа менеджером в CRM.

Позиции — только пока заказ не оплачен (до «оформления»): после передачи на
склад состав меняется лишь отгрузкой, закрытием залишку или возвратом.
Получатель и доставка — пока ничего не отгружено.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import CANCELLABLE_STATUSES, DELIVERY_METHODS, PAYMENT_METHODS, Customer, Order, OrderItem, Variant
from app.services.audit import audit
from app.services.notify import enqueue
from app.services.stock import StockError, lock_stocks
from app.services.utils import money
from app.services.workflow import Actor, lock_order


def recalc_totals(order: Order) -> None:
    settings = get_settings()
    order.items_total = money(sum((i.line_total for i in order.items), Decimal("0")))
    order.has_backorder = any(i.qty_reserved < i.qty_remaining for i in order.items)
    if order.payment_method == "advance":
        order.prepay_amount = min(money(settings.advance_amount), order.items_total)
    elif order.payment_method == "full":
        order.prepay_amount = order.items_total
    else:
        order.prepay_amount = Decimal("0")


def _audit(session: AsyncSession, actor: Actor, action: str, order: Order, data: dict) -> None:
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


async def _editable(session: AsyncSession, order_id: int) -> Order:
    order = await lock_order(session, order_id)
    if order.status not in CANCELLABLE_STATUSES:
        raise StockError(f"Склад замовлення можна змінювати лише до підтвердження оплати («{order.status_label}»)")
    return order


def _apply_qty(item: OrderItem, variant: Variant, stock_free: int, qty: int) -> int:
    """Новое количество позиции; возвращает изменение резерва."""
    if qty > get_settings().max_line_qty:
        raise StockError("Забагато одиниць")
    reserve = min(qty, item.qty_reserved + stock_free)
    if reserve < qty and not variant.allow_preorder:
        raise StockError(f"«{variant.title}»: доступно лише {item.qty_reserved + stock_free} шт")
    delta = reserve - item.qty_reserved
    item.qty_ordered = qty
    item.qty_reserved = reserve
    return delta


async def set_item_qty(session: AsyncSession, order_id: int, item_id: int, qty: int, actor: Actor) -> Order:
    """Изменить количество; 0 — удалить позицию."""
    if qty < 0:
        raise StockError("Кількість не може бути від'ємною")
    try:
        order = await _editable(session, order_id)
        item = next((i for i in order.items if i.id == item_id), None)
        if item is None:
            raise StockError("Позицію не знайдено")
        if qty == 0 and len(order.items) == 1:
            raise StockError("Це остання позиція — скасуйте замовлення")
        stock = (await lock_stocks(session, {item.variant_id}))[item.variant_id]
        old = item.qty_ordered
        if qty == 0:
            stock.reserved -= item.qty_reserved
            await session.delete(item)
            await session.flush()
            await session.refresh(order, ["items"])
        else:
            variant = await session.get(Variant, item.variant_id)
            assert variant is not None
            stock.reserved += _apply_qty(item, variant, stock.available, qty)
        recalc_totals(order)
        _audit(session, actor, "order.item_changed", order, {"sku": item.sku, "from": old, "to": qty})
        enqueue(session, "manager", "refresh", order.id)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def add_item(session: AsyncSession, order_id: int, sku: str, qty: int, actor: Actor) -> Order:
    if qty <= 0:
        raise StockError("Кількість має бути більшою за нуль")
    try:
        order = await _editable(session, order_id)
        variant = await session.scalar(select(Variant).where(Variant.sku == sku.strip()))
        if variant is None or not variant.is_active:
            raise StockError(f"Товар з артикулом «{sku}» не знайдено або вимкнено")
        stock = (await lock_stocks(session, {variant.id}))[variant.id]
        item = next((i for i in order.items if i.variant_id == variant.id), None)
        if item is None:
            title = variant.title + (f" {variant.options_label}" if variant.options_label else "")
            item = OrderItem(
                variant_id=variant.id,
                sku=variant.sku,
                title=title,
                price=money(variant.price),
                qty_ordered=0,
                qty_shipped=0,
                qty_reserved=0,
                qty_returned=0,
            )
            order.items.append(item)
        stock.reserved += _apply_qty(item, variant, stock.available, item.qty_ordered + qty)
        recalc_totals(order)
        _audit(session, actor, "order.item_added", order, {"sku": variant.sku, "qty": qty})
        enqueue(session, "manager", "refresh", order.id)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


@dataclass
class RecipientData:
    first_name: str
    last_name: str
    phone: str  # нормализован
    delivery_method: str
    city_name: str
    branch_name: str
    payment_method: str | None
    comment: str


async def update_recipient(session: AsyncSession, order_id: int, data: RecipientData, actor: Actor) -> Order:
    if data.delivery_method not in DELIVERY_METHODS:
        raise StockError("Невідомий спосіб доставки")
    if data.payment_method and data.payment_method not in PAYMENT_METHODS:
        raise StockError("Невідомий спосіб оплати")
    if not data.first_name.strip() or not data.last_name.strip():
        raise StockError("Вкажіть ім'я та прізвище")
    try:
        order = await lock_order(session, order_id)
        if order.status == "cancelled" or any(i.qty_shipped for i in order.items):
            raise StockError("Після відвантаження дані отримувача змінювати не можна")
        before = {
            "name": order.full_name,
            "phone": order.recipient_phone,
            "delivery": order.delivery_method,
            "city": order.city_name,
            "branch": order.branch_name,
            "payment": order.payment_method,
        }
        if (data.city_name, data.branch_name) != (order.city_name, order.branch_name):
            # Адрес введён вручную — справочники НП больше не подтверждают его.
            order.np_city_ref = order.np_warehouse_ref = None
            order.np_verified = False
        order.recipient_first_name = data.first_name.strip()
        order.recipient_last_name = data.last_name.strip()
        order.recipient_phone = data.phone
        order.delivery_method = data.delivery_method
        order.city_name = data.city_name.strip()
        order.branch_name = data.branch_name.strip()
        order.comment = data.comment.strip()
        if data.payment_method != order.payment_method and order.status in CANCELLABLE_STATUSES:
            order.payment_method = data.payment_method
            recalc_totals(order)
        _audit(session, actor, "order.recipient_changed", order, {"before": before})
        enqueue(session, "manager", "refresh", order.id)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def set_note_and_partner(
    session: AsyncSession, order_id: int, note: str, partner_id: int | None, actor: Actor
) -> Order:
    """Внутренняя заметка и партнёр, который привёл клиента (процент фиксируется в заказе)."""
    try:
        order = await lock_order(session, order_id)
        data: dict = {}
        if note != order.internal_note:
            order.internal_note = note
            data["note"] = True
        if partner_id != order.partner_id:
            if partner_id is not None:
                partner = await session.get(Customer, partner_id)
                if partner is None or not partner.is_partner:
                    raise StockError("Партнера не знайдено")
                if partner.id == order.customer_id:
                    raise StockError("Клієнт не може бути партнером власного замовлення")
                order.partner_percent = partner.commission_percent
            else:
                order.partner_percent = Decimal("0")
            order.partner_id = partner_id
            data["partner_id"] = partner_id
            data["percent"] = str(order.partner_percent)
        if data:
            _audit(session, actor, "order.meta_changed", order, data)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise
