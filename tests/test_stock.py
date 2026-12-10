"""Склад и финансы: отгрузки (частичные), резерв, приход под заказы, списание, инвентаризация, возвраты."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Notification, Order, Stock, StockMovement, StockSubscription
from app.services import finance, order_edit, stock, workflow
from app.services.orders import create_order
from app.services.workflow import Actor, WorkflowError
from tests.test_orders import data

CRM = Actor("user", None, "crm")


async def get_stock(vid):
    async with SessionLocal() as s:
        st = await s.get(Stock, vid)
        return st.on_hand, st.reserved


async def paid_order(session, cart, method="full"):
    order = await create_order(session, cart, data(method=method))
    oid = order.id
    await workflow.confirm_payment(session, oid, CRM)
    return oid


async def items_of(session, oid):
    order = await session.scalar(select(Order).where(Order.id == oid).execution_options(populate_existing=True))
    return order, {i.sku: i for i in order.items}


async def test_ship_requires_payment(session, catalog):
    order = await create_order(session, {catalog["black"]: 2}, data())
    oid, item_id = order.id, order.items[0].id
    with pytest.raises(WorkflowError, match="оплачене"):
        await stock.ship(session, oid, {item_id: 2}, CRM)
    assert await get_stock(catalog["black"]) == (12, 2)


async def test_partial_then_full_shipment(session, catalog):
    oid = await paid_order(session, {catalog["black"]: 5})
    order, items = await items_of(session, oid)
    item_id = items["PETG-BLK"].id
    sh = await stock.ship(session, oid, {item_id: 2}, CRM, ttn="20450000000001")
    assert sh.label.endswith("/1") and sh.ttn == "20450000000001"
    order, items = await items_of(session, oid)
    i = items["PETG-BLK"]
    assert (i.qty_ordered, i.qty_shipped, i.qty_remaining, i.qty_reserved) == (5, 2, 3, 3)
    assert order.status == "paid"
    assert await get_stock(catalog["black"]) == (10, 3)

    with pytest.raises(WorkflowError, match="від 0 до 3"):
        await stock.ship(session, oid, {item_id: 4}, CRM)

    sh2 = await stock.ship(session, oid, {item_id: 3}, CRM)
    assert sh2.seq == 2
    order, items = await items_of(session, oid)
    assert order.status == "shipped" and items["PETG-BLK"].qty_remaining == 0
    assert await get_stock(catalog["black"]) == (7, 0)
    moves = (await session.scalars(select(StockMovement).where(StockMovement.type == "shipment"))).all()
    assert sorted(m.qty for m in moves) == [-3, -2]
    # После оформления заказ отменить нельзя
    with pytest.raises(WorkflowError):
        await workflow.cancel_order(session, oid, CRM, "x")


async def test_ship_cannot_take_other_orders_reserve(session, catalog):
    # Grey: 1 шт. Предзаказ белого — 0 на складе; проверяем, что резерв чужого заказа не отгружается.
    first = await paid_order(session, {catalog["grey"]: 1})
    second = await create_order(session, {catalog["white"]: 2}, data(phone="0671112233"))
    sid = second.id
    await workflow.confirm_payment(session, sid, CRM)
    _, items = await items_of(session, sid)
    with pytest.raises(WorkflowError, match="вільно лише 0"):
        await stock.ship(session, sid, {items["PLA-WHT"].id: 1}, CRM)
    assert first


async def test_receipt_allocates_backorders_fifo_and_notifies(session, catalog):
    o1 = await create_order(session, {catalog["white"]: 2}, data(phone="0671112233"))
    o2 = await create_order(session, {catalog["white"]: 2}, data(phone="0671112234"))
    n1, n2, id1, id2 = o1.number, o2.number, o1.id, o2.id
    assert o1.has_backorder and o2.has_backorder
    session.add(StockSubscription(variant_id=catalog["white"], contact="+380500000000"))
    await session.execute(Notification.__table__.delete())
    await session.commit()

    res = await stock.receipt(session, {catalog["white"]: 3}, "Накладна 15", CRM)
    assert res.allocated == {n1: 2, n2: 1}
    assert res.completed_orders == [n1]
    assert res.subscribers == 0  # всё ушло в резерв — свободного нет
    assert await get_stock(catalog["white"]) == (3, 3)
    o1 = await session.get(Order, id1, populate_existing=True)
    o2 = await session.get(Order, id2, populate_existing=True)
    assert not o1.has_backorder and o2.has_backorder

    res = await stock.receipt(session, {catalog["white"]: 5}, "Накладна 16", CRM)
    assert res.allocated == {n2: 2} and res.subscribers == 1
    texts = [n.payload.get("text", "") for n in (await session.scalars(select(Notification))).all()]
    assert any("товар надійшов" in t for t in texts)
    assert any("+380500000000" in t for t in texts)


async def test_write_off_only_free_stock(session, catalog):
    await create_order(session, {catalog["black"]: 10}, data())
    with pytest.raises(WorkflowError, match="не більше 2"):
        await stock.write_off(session, catalog["black"], 3, "брак", CRM)
    with pytest.raises(WorkflowError, match="причину"):
        await stock.write_off(session, catalog["black"], 1, " ", CRM)
    await stock.write_off(session, catalog["black"], 2, "брак", CRM)
    assert await get_stock(catalog["black"]) == (10, 10)


async def test_inventory(session, catalog):
    await create_order(session, {catalog["black"]: 4}, data())
    with pytest.raises(WorkflowError, match="менший за резерв"):
        await stock.inventory(session, {catalog["black"]: 3}, "", CRM)
    diffs = await stock.inventory(session, {catalog["black"]: 9, catalog["grey"]: 1}, "Ревізія", CRM)
    assert diffs == {catalog["black"]: -3}
    assert await get_stock(catalog["black"]) == (9, 4)


async def test_return_restock_and_balance(session, catalog):
    oid = await paid_order(session, {catalog["black"]: 2}, method="cod")
    _, items = await items_of(session, oid)
    black_id = items["PETG-BLK"].id
    await stock.ship(session, oid, {black_id: 2}, CRM)
    order = await session.get(Order, oid, populate_existing=True)
    bal = await finance.customer_balance(session, order.customer_id)
    assert bal.balance == Decimal("-1292.00")  # наложка ещё не пришла
    assert [r.order.id for r in await finance.cod_pending(session)] == [oid]

    customer_id = order.customer_id
    await stock.return_goods(session, oid, {black_id: 1}, CRM, restock=True, reason="відмова")
    assert await get_stock(catalog["black"]) == (11, 0)
    with pytest.raises(WorkflowError, match="від 0 до 1"):
        await stock.return_goods(session, oid, {black_id: 2}, CRM, restock=True, reason="x")

    await finance.add_payment(
        session, kind="cod", channel="np", amount=Decimal("646"), paid_on=date.today(), order_id=oid, actor=CRM
    )
    bal = await finance.customer_balance(session, customer_id)
    assert bal.balance == Decimal("0.00")
    assert await finance.cod_pending(session) == []

    today = date.today()
    report = await finance.sales_report(session, today, today)
    assert [(r.sku, r.shipped, r.returned, r.net, r.amount) for r in report] == [
        ("PETG-BLK", 2, 1, 1, Decimal("646.00"))
    ]


async def test_close_remainder(session, catalog):
    oid = await paid_order(session, {catalog["black"]: 3, catalog["grey"]: 1})
    _, items = await items_of(session, oid)
    black_id = items["PETG-BLK"].id
    with pytest.raises(WorkflowError, match="Нічого не відвантажено"):
        await stock.close_remainder(session, oid, "відмова", CRM)
    await stock.ship(session, oid, {black_id: 1}, CRM)
    order = await stock.close_remainder(session, oid, "клієнт відмовився", CRM)
    order, items = await items_of(session, oid)
    assert order.status == "shipped"
    assert list(items) == ["PETG-BLK"] and items["PETG-BLK"].qty_ordered == 1
    assert order.items_total == Decimal("646.00")
    assert await get_stock(catalog["black"]) == (11, 0)
    assert await get_stock(catalog["grey"]) == (1, 0)


async def test_edit_items_before_payment(session, catalog):
    order = await create_order(session, {catalog["black"]: 2}, data(method="advance"))
    oid, item_id = order.id, order.items[0].id
    o = await order_edit.set_item_qty(session, oid, item_id, 5, CRM)
    assert (o.items_total, o.prepay_amount) == (Decimal("3230.00"), Decimal("500.00"))
    assert o.items_total == Decimal("3230.00") and o.prepay_amount == Decimal("500.00")
    assert await get_stock(catalog["black"]) == (12, 5)
    with pytest.raises(WorkflowError, match="доступно лише 1"):
        await order_edit.add_item(session, oid, "PETG-GRY", 2, CRM)
    o = await order_edit.add_item(session, oid, "PETG-GRY", 1, CRM)
    assert len(o.items) == 2
    with pytest.raises(WorkflowError):
        await order_edit.set_item_qty(session, oid, 999999, 1, CRM)
    o = await order_edit.set_item_qty(session, oid, item_id, 0, CRM)
    assert [i.sku for i in o.items] == ["PETG-GRY"] and o.items_total == Decimal("646.00")
    assert await get_stock(catalog["black"]) == (12, 0)
    await workflow.confirm_payment(session, oid, CRM)
    with pytest.raises(WorkflowError, match="до підтвердження оплати"):
        await order_edit.add_item(session, oid, "PETG-BLK", 1, CRM)


async def test_partner_commission(session, catalog):
    from app.models import Customer

    partner = Customer(phone="+380501234567", first_name="Партнер", last_name="Один", is_partner=True,
                       commission_percent=Decimal("10"))  # fmt: skip
    session.add(partner)
    await session.commit()
    pid = partner.id
    oid = await paid_order(session, {catalog["black"]: 2})
    await order_edit.set_note_and_partner(session, oid, "VIP", pid, CRM)
    _, items = await items_of(session, oid)
    await stock.ship(session, oid, {items["PETG-BLK"].id: 2}, CRM)
    c = await finance.partner_commission(session, pid)
    assert (c.base, c.accrued, c.balance) == (Decimal("1292.00"), Decimal("129.20"), Decimal("129.20"))
    await finance.add_payment(
        session, kind="payout", channel="card", amount=Decimal("100"), paid_on=date.today(), customer_id=pid, actor=CRM
    )
    c = await finance.partner_commission(session, pid)
    assert c.balance == Decimal("29.20")
    with pytest.raises(WorkflowError, match="лише партнеру"):
        await finance.add_payment(
            session, kind="payout", channel="card", amount=Decimal("1"), paid_on=date.today(),
            customer_id=999999, actor=CRM,
        )  # fmt: skip
