"""Оформление заказа на сайте: клиент, номер, позиции, резерв, уведомление менеджеру."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import Request
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Customer, Order, OrderItem, Stock, Variant
from app.services.audit import audit
from app.services.notify import enqueue
from app.services.utils import fmt_money, money


class OrderError(Exception):
    pass


class EmptyCart(OrderError):
    pass


class NotEnoughStock(OrderError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class CheckoutData:
    first_name: str
    last_name: str
    phone: str  # уже нормализован
    delivery_method: str  # np / pickup / ukrposhta
    city_name: str = ""
    branch_name: str = ""
    np_city_ref: str | None = None
    np_warehouse_ref: str | None = None
    np_verified: bool = True
    payment_method: str | None = None  # cod / advance / full / None
    comment: str = ""


def format_order_number(seq: int) -> str:
    s = get_settings()
    return f"{s.order_number_prefix}{seq:0{s.order_number_width}d}"


async def next_order_number(session: AsyncSession) -> str:
    seq = await session.scalar(text("SELECT nextval('order_number_seq')"))
    return format_order_number(int(seq))


async def upsert_customer(session: AsyncSession, data: CheckoutData) -> int:
    stmt = (
        pg_insert(Customer)
        .values(phone=data.phone, first_name=data.first_name, last_name=data.last_name)
        .on_conflict_do_update(
            index_elements=[Customer.phone],
            set_={"first_name": data.first_name, "last_name": data.last_name},
        )
        .returning(Customer.id)
    )
    return int(await session.scalar(stmt))  # type: ignore[arg-type]


async def create_order(
    session: AsyncSession,
    cart: dict[int, int],
    data: CheckoutData,
    request: Request | None = None,
) -> Order:
    """Создаёт заказ «Створений», резервирует товар и ставит карточку в бот менеджера.

    Строки `stock` блокируются FOR UPDATE в порядке variant_id, поэтому два
    одновременных заказа на последнюю катушку не продадут её дважды.
    Резерв ставится только на свободный остаток; для товаров «під замовлення»
    недостающее количество остаётся без резерва (has_backorder).
    Уведомление пишется в outbox в той же транзакции: заказ без уведомления
    (или уведомление без заказа) невозможен.
    """
    settings = get_settings()
    cart = {vid: qty for vid, qty in cart.items() if qty > 0}
    if not cart:
        raise EmptyCart("Кошик порожній")

    try:
        variant_ids = sorted(cart)
        stocks = {
            s.variant_id: s
            for s in (
                await session.scalars(
                    select(Stock)
                    .where(Stock.variant_id.in_(variant_ids))
                    .order_by(Stock.variant_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).all()
        }
        variants = {
            v.id: v
            for v in (
                await session.scalars(
                    select(Variant).where(Variant.id.in_(variant_ids)).execution_options(populate_existing=True)
                )
            )
            .unique()
            .all()
        }

        problems: list[str] = []
        lines: list[tuple[Variant, int, int]] = []  # variant, qty, reserve
        for vid in variant_ids:
            qty = cart[vid]
            variant = variants.get(vid)
            if variant is None or not variant.is_active or not variant.product.is_active:
                problems.append("Товар більше не продається")
                continue
            stock = stocks.get(vid)
            free = max(stock.on_hand - stock.reserved, 0) if stock else 0
            if qty > free and not variant.allow_preorder:
                problems.append(f"«{variant.title}»: доступно лише {free} шт")
                continue
            if qty > settings.max_line_qty:
                problems.append(f"«{variant.title}»: забагато одиниць")
                continue
            lines.append((variant, qty, min(qty, free)))
        if problems:
            raise NotEnoughStock(problems)

        customer_id = await upsert_customer(session, data)
        number = await next_order_number(session)
        now = datetime.now(UTC)

        order = Order(
            number=number,
            status="created",
            customer_id=customer_id,
            recipient_first_name=data.first_name,
            recipient_last_name=data.last_name,
            recipient_phone=data.phone,
            delivery_method=data.delivery_method,
            np_city_ref=data.np_city_ref,
            np_warehouse_ref=data.np_warehouse_ref,
            np_verified=data.np_verified,
            city_name=data.city_name,
            branch_name=data.branch_name,
            payment_method=data.payment_method,
            items_total=Decimal("0"),
            comment=data.comment,
            auto_cancel_at=now + timedelta(days=settings.order_unpaid_ttl_days),
        )
        total = Decimal("0.00")
        has_backorder = False
        for variant, qty, reserve in lines:
            price = money(variant.price)
            total += price * qty
            has_backorder |= reserve < qty
            if reserve:
                stocks[variant.id].reserved += reserve
            title = variant.title + (f" {variant.options_label}" if variant.options_label else "")
            order.items.append(
                OrderItem(
                    variant_id=variant.id,
                    sku=variant.sku,
                    title=title,
                    price=price,
                    qty_ordered=qty,
                    qty_shipped=0,
                    qty_reserved=reserve,
                )
            )
        order.items_total = money(total)
        order.has_backorder = has_backorder
        if data.payment_method == "advance":
            order.prepay_amount = min(money(settings.advance_amount), order.items_total)
        elif data.payment_method == "full":
            order.prepay_amount = order.items_total
        session.add(order)
        await session.flush()
        enqueue(session, "manager", "order_card", order.id, header="🆕 Нове замовлення")
        audit(
            session,
            action="order.created",
            entity="order",
            entity_id=order.id,
            actor_id=customer_id,
            data={
                "number": order.number,
                "total": str(order.items_total),
                "delivery": order.delivery_method,
                "payment_method": order.payment_method,
                "items": [
                    {"sku": i.sku, "qty": i.qty_ordered, "reserved": i.qty_reserved, "price": str(i.price)}
                    for i in order.items
                ],
            },
            request=request,
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return order


def order_summary_text(order: Order) -> str:
    """Автоответ в формате учётки:

    Замовлення S-001391 на 1292.00 грн — усе є в наявності
    Склад замовлення:
    PETG Grey — 2 шт × 646.00 = 1292.00 грн
    Сума: 1292.00 грн
    """
    head = f"Замовлення {order.number} на {fmt_money(order.items_total)} грн — "
    head += "частина товарів під замовлення" if order.has_backorder else "усе є в наявності"
    lines = [head, "Склад замовлення:"]
    for item in order.items:
        line = f"{item.title} — {item.qty_ordered} шт × {fmt_money(item.price)} = {fmt_money(item.line_total)} грн"
        if item.qty_reserved < item.qty_ordered:
            line += f" (під замовлення: {item.qty_ordered - item.qty_reserved} шт)"
        lines.append(line)
    lines.append(f"Сума: {fmt_money(order.items_total)} грн")
    return "\n".join(lines)
