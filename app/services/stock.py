"""Склад: приход, списание, инвентаризация, отгрузка (в т.ч. частичная), возврат.

Порядок блокировок везде один: сначала строки заказов (по id), затем строки
остатков (по variant_id). Так параллельные действия не взаимоблокируются, а
резерв не «утекает».

Остаток меняется только здесь и при импорте; каждое изменение — строка
в stock_movement (журнал только на вставку).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Order,
    OrderItem,
    Shipment,
    ShipmentItem,
    Stock,
    StockMovement,
    StockSubscription,
    Variant,
)
from app.services.audit import audit
from app.services.notify import enqueue
from app.services.workflow import Actor, WorkflowError, lock_order, refresh_cards

# Заказы, под которые держим резерв и на которые распределяем приход.
OPEN_STATUSES = ("created", "confirmed", "paid")


class StockError(WorkflowError):
    """Складская операция невозможна; текст показывается сотруднику."""


@dataclass
class ReceiptResult:
    lines: int = 0
    units: int = 0
    allocated: dict[str, int] = field(default_factory=dict)  # номер заказа → штук зарезервировано
    completed_orders: list[str] = field(default_factory=list)  # заказы, где теперь всё в наличии
    subscribers: int = 0


async def lock_stocks(session: AsyncSession, variant_ids: list[int] | set[int]) -> dict[int, Stock]:
    """Блокирует строки остатков; недостающие создаёт с нулём."""
    ids = sorted(set(variant_ids))
    if not ids:
        return {}
    await session.execute(
        pg_insert(Stock)
        .values([{"variant_id": v, "on_hand": 0, "reserved": 0} for v in ids])
        .on_conflict_do_nothing(index_elements=[Stock.variant_id])
    )
    rows = await session.scalars(
        select(Stock)
        .where(Stock.variant_id.in_(ids))
        .order_by(Stock.variant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {s.variant_id: s for s in rows.all()}


def _move(
    session: AsyncSession,
    stock: Stock,
    type_: str,
    qty: int,
    actor: Actor,
    *,
    reason: str = "",
    order_id: int | None = None,
    shipment_id: int | None = None,
) -> None:
    stock.on_hand += qty
    if stock.on_hand < 0 or stock.reserved > stock.on_hand:
        raise StockError("Залишок не може стати меншим за резерв")
    session.add(
        StockMovement(
            variant_id=stock.variant_id,
            type=type_,
            qty=qty,
            on_hand_after=stock.on_hand,
            reason=reason,
            order_id=order_id,
            shipment_id=shipment_id,
            source=actor.source,
            staff_id=actor.id if actor.type == "user" else None,
        )
    )


def _audit(session: AsyncSession, actor: Actor, action: str, entity: str, entity_id: int | None, data: dict) -> None:
    audit(
        session,
        action=action,
        entity=entity,
        entity_id=entity_id,
        actor_type=actor.type,
        actor_id=actor.id,
        source=actor.source,
        data=data,
    )


async def _variants(session: AsyncSession, ids: set[int]) -> dict[int, Variant]:
    rows = await session.scalars(select(Variant).where(Variant.id.in_(ids)))
    return {v.id: v for v in rows.unique().all()}


# ------------------------------------------------------------------ приход


async def receipt(session: AsyncSession, lines: dict[int, int], reason: str, actor: Actor) -> ReceiptResult:
    """Приход товара. Свободный остаток сразу резервируется под открытые заказы
    «під замовлення» (FIFO по номеру), менеджеру уходит сообщение.
    """
    lines = {vid: qty for vid, qty in lines.items() if qty}
    if not lines:
        raise StockError("Вкажіть хоча б одну позицію")
    if any(q < 0 for q in lines.values()):
        raise StockError("Кількість має бути додатною")
    res = ReceiptResult(lines=len(lines), units=sum(lines.values()))
    try:
        variants = await _variants(session, set(lines))
        if len(variants) != len(lines):
            raise StockError("Товар не знайдено")
        # Заказы, ждущие этот товар: блокируем раньше остатков.
        waiting = (
            await session.scalars(
                select(OrderItem.order_id)
                .join(Order, Order.id == OrderItem.order_id)
                .where(
                    OrderItem.variant_id.in_(list(lines)),
                    Order.status.in_(OPEN_STATUSES),
                    OrderItem.qty_reserved < OrderItem.qty_ordered - OrderItem.qty_shipped,
                )
                .distinct()
            )
        ).all()
        order_ids = sorted(waiting)
        if order_ids:
            await session.execute(select(Order.id).where(Order.id.in_(order_ids)).order_by(Order.id).with_for_update())
        stocks = await lock_stocks(session, set(lines))
        for vid, qty in lines.items():
            _move(session, stocks[vid], "receipt", qty, actor, reason=reason)

        touched: set[int] = set()
        if order_ids:
            items = (
                await session.scalars(
                    select(OrderItem)
                    .join(Order, Order.id == OrderItem.order_id)
                    .where(
                        OrderItem.order_id.in_(order_ids),
                        OrderItem.variant_id.in_(list(lines)),
                        Order.status.in_(OPEN_STATUSES),
                    )
                    .order_by(OrderItem.order_id, OrderItem.id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            for item in items:
                stock = stocks[item.variant_id]
                need = item.qty_remaining - item.qty_reserved
                take = min(need, stock.available)
                if take <= 0:
                    continue
                item.qty_reserved += take
                stock.reserved += take
                touched.add(item.order_id)
            await session.flush()
            if touched:
                orders = (
                    await session.scalars(
                        select(Order)
                        .where(Order.id.in_(touched))
                        .order_by(Order.id)
                        .execution_options(populate_existing=True)
                    )
                ).all()
                for order in orders:
                    got = sum(i.qty_reserved for i in order.items if i.variant_id in lines)
                    res.allocated[order.number] = got
                    full = all(i.qty_reserved >= i.qty_remaining for i in order.items)
                    if full and order.has_backorder:
                        order.has_backorder = False
                        res.completed_orders.append(order.number)
                        text = f"📦 {order.number}: товар надійшов, тепер усе є в наявності та зарезервовано."
                    else:
                        text = f"📦 {order.number}: надійшла частина товару під замовлення, резерв оновлено."
                    enqueue(session, "manager", "text", order.id, text=text)
                    refresh_cards(session, order)

        # «Повідомити про появу»: передаём контакты менеджеру.
        for vid, stock in stocks.items():
            if stock.available <= 0:
                continue
            subs = (
                await session.scalars(
                    select(StockSubscription).where(
                        StockSubscription.variant_id == vid, StockSubscription.notified_at.is_(None)
                    )
                )
            ).all()
            if not subs:
                continue
            now = datetime.now(UTC)
            for sub in subs:
                sub.notified_at = now
            res.subscribers += len(subs)
            contacts = "\n".join(f"• {s.contact}" for s in subs)
            enqueue(
                session,
                "manager",
                "text",
                text=f"🔔 «{variants[vid].title}» знову в наявності ({stock.available} шт). "
                f"Просили повідомити:\n{contacts}",
            )
        _audit(
            session,
            actor,
            "stock.receipt",
            "stock",
            None,
            {
                "reason": reason,
                "lines": {variants[v].sku: q for v, q in lines.items()},
                "allocated": res.allocated,
            },
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return res


# ---------------------------------------------------------------- списание


async def write_off(session: AsyncSession, variant_id: int, qty: int, reason: str, actor: Actor) -> Stock:
    """Списание брака/потерь. Только из свободного остатка: резерв заказов не трогаем."""
    if qty <= 0:
        raise StockError("Кількість має бути більшою за нуль")
    if not reason.strip():
        raise StockError("Вкажіть причину списання")
    try:
        variants = await _variants(session, {variant_id})
        if not variants:
            raise StockError("Товар не знайдено")
        stock = (await lock_stocks(session, {variant_id}))[variant_id]
        if qty > stock.available:
            raise StockError(f"Можна списати не більше {stock.available} шт (решта в резерві замовлень)")
        _move(session, stock, "write_off", -qty, actor, reason=reason.strip())
        _audit(
            session,
            actor,
            "stock.write_off",
            "variant",
            variant_id,
            {"sku": variants[variant_id].sku, "qty": qty, "reason": reason.strip()},
        )
        await session.commit()
        return stock
    except Exception:
        await session.rollback()
        raise


# ----------------------------------------------------------- инвентаризация


async def inventory(session: AsyncSession, counts: dict[int, int], note: str, actor: Actor) -> dict[int, int]:
    """Фактические остатки по пересчёту. Возвращает {variant_id: разница}.

    Факт не может быть меньше резерва: сначала нужно снять резерв (отменить
    или изменить заказ), иначе заказ останется без товара.
    """
    if not counts:
        raise StockError("Немає позицій для інвентаризації")
    if any(c < 0 for c in counts.values()):
        raise StockError("Фактична кількість не може бути від'ємною")
    try:
        variants = await _variants(session, set(counts))
        stocks = await lock_stocks(session, set(counts))
        problems = [
            f"{variants[v].sku}: факт {c} менший за резерв {stocks[v].reserved}"
            for v, c in counts.items()
            if c < stocks[v].reserved
        ]
        if problems:
            raise StockError("; ".join(problems))
        diffs: dict[int, int] = {}
        for vid, actual in sorted(counts.items()):
            diff = actual - stocks[vid].on_hand
            if diff:
                _move(session, stocks[vid], "adjustment", diff, actor, reason=note or "Інвентаризація")
                diffs[vid] = diff
        _audit(
            session,
            actor,
            "stock.inventory",
            "stock",
            None,
            {"note": note, "checked": len(counts), "diffs": {variants[v].sku: d for v, d in diffs.items()}},
        )
        await session.commit()
        return diffs
    except Exception:
        await session.rollback()
        raise


# ------------------------------------------------------- отгрузка и возврат


async def _next_seq(session: AsyncSession, order_id: int, kind: str) -> int:
    last = await session.scalar(
        select(func.max(Shipment.seq)).where(Shipment.order_id == order_id, Shipment.kind == kind)
    )
    return int(last or 0) + 1


async def ship(
    session: AsyncSession,
    order_id: int,
    quantities: dict[int, int],
    actor: Actor,
    *,
    ttn: str = "",
    comment: str = "",
) -> Shipment:
    """Отгрузка (полная или частичная) оплаченного заказа.

    Сначала расходуется резерв позиции, недостающее — из свободного остатка.
    Когда отгружено всё, заказ становится «Відправлене».
    """
    quantities = {k: v for k, v in quantities.items() if v}
    if not quantities:
        raise StockError("Вкажіть кількість до відвантаження")
    try:
        order = await lock_order(session, order_id)
        if order.status != "paid":
            raise StockError(f"Відвантажувати можна лише оплачене замовлення (зараз «{order.status_label}»)")
        items = {i.id: i for i in order.items}
        for item_id, qty in quantities.items():
            item = items.get(item_id)
            if item is None:
                raise StockError("Позицію не знайдено")
            if qty < 0 or qty > item.qty_remaining:
                raise StockError(f"«{item.title}»: можна відвантажити від 0 до {item.qty_remaining} шт")
        stocks = await lock_stocks(session, {items[i].variant_id for i in quantities})

        shipment = Shipment(
            order_id=order.id,
            kind="shipment",
            seq=await _next_seq(session, order.id, "shipment"),
            ttn=ttn.strip() or order.ttn,
            comment=comment.strip(),
            restock=False,
            staff_id=actor.id if actor.type == "user" else None,
        )
        session.add(shipment)
        await session.flush()
        for item_id, qty in sorted(quantities.items()):
            item = items[item_id]
            stock = stocks[item.variant_id]
            from_reserve = min(qty, item.qty_reserved)
            extra = qty - from_reserve
            if extra > stock.available:
                raise StockError(
                    f"«{item.title}»: на складі вільно лише {stock.available} шт (+{item.qty_reserved} у резерві)"
                )
            item.qty_reserved -= from_reserve
            stock.reserved -= from_reserve
            item.qty_shipped += qty
            _move(
                session,
                stock,
                "shipment",
                -qty,
                actor,
                reason=f"Відвантаження {order.number}/{shipment.seq}",
                order_id=order.id,
                shipment_id=shipment.id,
            )
            session.add(ShipmentItem(shipment_id=shipment.id, order_item_id=item.id, qty=qty))

        done = all(i.qty_remaining == 0 for i in order.items)
        if done:
            order.status = "shipped"
        _audit(
            session,
            actor,
            "order.shipped" if done else "order.partially_shipped",
            "order",
            order.id,
            {
                "shipment": f"{order.number}/{shipment.seq}",
                "ttn": shipment.ttn,
                "items": {items[i].sku: q for i, q in quantities.items()},
            },
        )
        units = sum(quantities.values())
        tail = "замовлення відправлене повністю" if done else "частково, решта чекає"
        ttn_note = f", ТТН {shipment.ttn}" if shipment.ttn else ""
        enqueue(
            session,
            "manager",
            "text",
            order.id,
            text=f"🚚 {order.number}/{shipment.seq}: відвантажено {units} шт{ttn_note} — {tail}.",
        )
        refresh_cards(session, order)
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return await _load_shipment(session, shipment.id)


async def close_remainder(session: AsyncSession, order_id: int, reason: str, actor: Actor) -> Order:
    """Закрыть недогруз: клиент отказался от остатка после частичной отгрузки.

    Неотгруженные количества убираются из заказа, резерв снимается, сумма
    пересчитывается, заказ становится «Відправлене».
    """
    if not reason.strip():
        raise StockError("Вкажіть причину")
    try:
        order = await lock_order(session, order_id)
        if order.status != "paid":
            raise StockError("Закрити залишок можна лише в оплаченому замовленні")
        if not any(i.qty_shipped for i in order.items):
            raise StockError("Нічого не відвантажено — скористайтеся редагуванням або скасуванням")
        rest = [i for i in order.items if i.qty_remaining > 0]
        stocks = await lock_stocks(session, {i.variant_id for i in rest})
        removed: dict[str, int] = {}
        for item in rest:
            if item.qty_reserved:
                stocks[item.variant_id].reserved -= item.qty_reserved
                item.qty_reserved = 0
            removed[item.sku] = item.qty_remaining
            if item.qty_shipped == 0:
                await session.delete(item)
            else:
                item.qty_ordered = item.qty_shipped
        await session.flush()
        await session.refresh(order, ["items"])
        order.items_total = sum((i.line_total for i in order.items), Decimal("0"))
        order.has_backorder = False
        order.status = "shipped"
        _audit(session, actor, "order.remainder_closed", "order", order.id, {"reason": reason, "removed": removed})
        enqueue(session, "manager", "text", order.id, text=f"✂️ {order.number}: залишок закрито ({reason}).")
        refresh_cards(session, order)
        await session.commit()
        return order
    except Exception:
        await session.rollback()
        raise


async def return_goods(
    session: AsyncSession,
    order_id: int,
    quantities: dict[int, int],
    actor: Actor,
    *,
    restock: bool,
    reason: str,
) -> Shipment:
    """Возврат от клиента (отказ на почте, брак…). restock — товар годен и вернулся на склад."""
    quantities = {k: v for k, v in quantities.items() if v}
    if not quantities:
        raise StockError("Вкажіть кількість, що повертається")
    if not reason.strip():
        raise StockError("Вкажіть причину повернення")
    try:
        order = await lock_order(session, order_id)
        if order.status not in ("paid", "shipped"):
            raise StockError("Повернення можливе лише після відвантаження")
        items = {i.id: i for i in order.items}
        for item_id, qty in quantities.items():
            item = items.get(item_id)
            if item is None:
                raise StockError("Позицію не знайдено")
            if qty < 0 or qty > item.qty_returnable:
                raise StockError(f"«{item.title}»: можна повернути від 0 до {item.qty_returnable} шт")
        stocks = await lock_stocks(session, {items[i].variant_id for i in quantities}) if restock else {}
        doc = Shipment(
            order_id=order.id,
            kind="return",
            seq=await _next_seq(session, order.id, "return"),
            comment=reason.strip(),
            restock=restock,
            staff_id=actor.id if actor.type == "user" else None,
        )
        session.add(doc)
        await session.flush()
        for item_id, qty in sorted(quantities.items()):
            item = items[item_id]
            item.qty_returned += qty
            session.add(ShipmentItem(shipment_id=doc.id, order_item_id=item.id, qty=qty))
            if restock:
                _move(
                    session,
                    stocks[item.variant_id],
                    "return",
                    qty,
                    actor,
                    reason=f"Повернення {order.number}/П{doc.seq}: {reason.strip()}",
                    order_id=order.id,
                    shipment_id=doc.id,
                )
        _audit(
            session,
            actor,
            "order.returned",
            "order",
            order.id,
            {"restock": restock, "reason": reason, "items": {items[i].sku: q for i, q in quantities.items()}},
        )
        enqueue(
            session,
            "manager",
            "text",
            order.id,
            text=f"↩️ {order.number}: повернення {sum(quantities.values())} шт"
            + (" (на склад)" if restock else " (списано)")
            + f". Причина: {reason.strip()}",
        )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    return await _load_shipment(session, doc.id)


async def _load_shipment(session: AsyncSession, shipment_id: int) -> Shipment:
    shipment = await session.scalar(
        select(Shipment).where(Shipment.id == shipment_id).execution_options(populate_existing=True)
    )
    assert shipment is not None
    return shipment
