import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import AuditLog, Customer, Notification, Order, Stock
from app.services.orders import CheckoutData, NotEnoughStock, create_order, order_summary_text
from tests.conftest import CITY_REF, WH_REF


def data(phone="+380671234567", method: str | None = "full") -> CheckoutData:
    return CheckoutData(
        first_name="Тарас",
        last_name="Шевченко",
        phone=phone,
        delivery_method="np",
        city_name="Київ",
        branch_name="Відділення №1",
        np_city_ref=CITY_REF,
        np_warehouse_ref=WH_REF,
        payment_method=method,
    )


async def stock(vid: int) -> Stock:
    async with SessionLocal() as s:
        return await s.get(Stock, vid)


async def test_order_reserves_stock_and_numbers(session, catalog):
    order = await create_order(session, {catalog["black"]: 2, catalog["grey"]: 1}, data())
    assert order.number == "S-000001"
    assert order.status == "created"
    assert order.items_total == Decimal("1938.00")
    assert not order.has_backorder
    assert (await stock(catalog["black"])).reserved == 2
    assert (await stock(catalog["grey"])).reserved == 1
    item = next(i for i in order.items if i.sku == "PETG-BLK")
    assert (item.qty_ordered, item.qty_shipped, item.qty_remaining, item.qty_reserved) == (2, 0, 2, 2)

    second = await create_order(session, {catalog["black"]: 1}, data())
    assert second.number == "S-000002"
    # повторный заказ с тем же телефоном — тот же клиент CRM
    assert await session.scalar(select(func.count()).select_from(Customer)) == 1
    assert await session.scalar(select(func.count()).where(AuditLog.action == "order.created")) == 2


async def test_auto_cancel_deadline_is_5_days(session, catalog):
    before = datetime.now(UTC)
    order = await create_order(session, {catalog["black"]: 1}, data())
    assert timedelta(days=5) <= order.auto_cancel_at - before < timedelta(days=5, minutes=1)


async def test_not_enough_stock_rejected_without_side_effects(session, catalog):
    with pytest.raises(NotEnoughStock) as exc:
        await create_order(session, {catalog["grey"]: 2, catalog["black"]: 1}, data())
    assert "доступно лише 1 шт" in exc.value.problems[0]
    assert (await stock(catalog["black"])).reserved == 0
    assert await session.scalar(select(func.count()).select_from(Order)) == 0


async def test_out_of_stock_rejected(session, catalog):
    with pytest.raises(NotEnoughStock):
        await create_order(session, {catalog["red"]: 1}, data())


async def test_preorder_reserves_only_free_part(session, catalog):
    order = await create_order(session, {catalog["white"]: 3}, data(method="cod"))
    assert order.has_backorder
    assert order.items[0].qty_reserved == 0
    assert order.cod_amount == Decimal("1560.00")
    assert "під замовлення: 3 шт" in order_summary_text(order)


async def test_last_unit_cannot_be_sold_twice(catalog):
    """Два одновременных заказа на последнюю катушку: ровно один успешен."""

    async def attempt(phone):
        async with SessionLocal() as s:
            try:
                await create_order(s, {catalog["grey"]: 1}, data(phone=phone))
                return "ok"
            except NotEnoughStock:
                return "fail"

    results = await asyncio.gather(attempt("+380671111111"), attempt("+380672222222"))
    assert sorted(results) == ["fail", "ok"]
    st = await stock(catalog["grey"])
    assert (st.on_hand, st.reserved) == (1, 1)


async def test_payment_amounts(session, catalog):
    order = await create_order(session, {catalog["black"]: 2}, data(method="advance"))
    assert order.prepay_amount == Decimal("500.00")
    assert order.cod_amount == Decimal("792.00")
    order = await create_order(session, {catalog["black"]: 1}, data(method=None))
    assert order.payment_method is None and order.cod_amount == 0


async def test_new_order_goes_to_manager_queue(session, catalog):
    order = await create_order(session, {catalog["black"]: 1}, data())
    n = (await session.scalars(select(Notification))).all()
    assert [(x.bot, x.kind, x.order_id) for x in n] == [("manager", "order_card", order.id)]


async def test_summary_text_format(session, catalog):
    order = await create_order(session, {catalog["black"]: 2}, data())
    assert order_summary_text(order) == (
        "Замовлення S-000001 на 1292.00 грн — усе є в наявності\n"
        "Склад замовлення:\n"
        "PETG Sunlu Black 1.75 мм · 1 кг — 2 шт × 646.00 = 1292.00 грн\n"
        "Сума: 1292.00 грн"
    )
