from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog, Notification, Order, Stock
from app.services import workflow
from app.services.orders import create_order
from app.services.workflow import WorkflowError
from tests.test_orders import data

MANAGER, KEEPER = 111, 221


async def make_order(session, catalog, qty=2, method="full"):
    order = await create_order(session, {catalog["black"]: qty}, data(method=method))
    await session.execute(Notification.__table__.delete())  # очередь от оформления не нужна в этих тестах
    await session.commit()
    return order


async def queue(session):
    rows = (await session.scalars(select(Notification).order_by(Notification.id))).all()
    return [(n.bot, n.kind, n.payload.get("header") or n.payload.get("text", "")) for n in rows]


async def reserved(vid):
    async with SessionLocal() as s:
        return (await s.get(Stock, vid)).reserved


async def test_confirm_then_pay_sends_to_warehouse(session, catalog):
    order = await make_order(session, catalog)
    o = await workflow.confirm_order(session, order.id, MANAGER)
    assert o.status == "confirmed" and o.confirmed_at
    o = await workflow.confirm_payment(session, order.id, MANAGER)
    assert o.status == "paid" and o.payment_confirmed_by == MANAGER
    q = await queue(session)
    assert ("warehouse", "order_card", "📦 Зібрати замовлення") in q
    assert await session.scalar(select(AuditLog.action).where(AuditLog.action == "order.payment_confirmed"))
    assert await reserved(catalog["black"]) == 2  # резерв держится до отгрузки


async def test_pay_directly_from_created(session, catalog):
    order = await make_order(session, catalog)
    o = await workflow.confirm_payment(session, order.id, MANAGER)
    assert o.status == "paid" and o.confirmed_at is not None


async def test_double_payment_click_rejected(session, catalog):
    order = await make_order(session, catalog)
    oid = order.id
    await workflow.confirm_payment(session, oid, MANAGER)
    with pytest.raises(WorkflowError):
        await workflow.confirm_payment(session, oid, MANAGER)
    q = await queue(session)
    assert sum(1 for b, k, _ in q if b == "warehouse" and k == "order_card") == 1


async def test_cancel_releases_reserve(session, catalog):
    order = await make_order(session, catalog)
    assert await reserved(catalog["black"]) == 2
    o = await workflow.cancel_order(session, order.id, MANAGER, "Клієнт передумав")
    assert o.status == "cancelled" and o.cancel_reason == "Клієнт передумав"
    assert await reserved(catalog["black"]) == 0
    assert all(i.qty_reserved == 0 for i in o.items)


async def test_paid_order_cannot_be_cancelled(session, catalog):
    order = await make_order(session, catalog)
    oid = order.id
    await workflow.confirm_payment(session, oid, MANAGER)
    with pytest.raises(WorkflowError, match="не можна скасувати"):
        await workflow.cancel_order(session, oid, MANAGER, "x")
    assert await reserved(catalog["black"]) == 2


async def test_auto_cancel_after_5_days(session, catalog):
    old = await make_order(session, catalog, qty=1)
    fresh = await make_order(session, catalog, qty=1)
    paid = await make_order(session, catalog, qty=1)
    await workflow.confirm_payment(session, paid.id, MANAGER)
    assert await workflow.auto_cancel_expired(session, datetime.now(UTC)) == []
    assert await workflow.auto_cancel_expired(session, datetime.now(UTC) + timedelta(days=5, minutes=1)) == [
        old.number,
        fresh.number,
    ]
    async with SessionLocal() as s:
        statuses = {o.number: o.status for o in (await s.scalars(select(Order))).all()}
    assert statuses == {old.number: "cancelled", fresh.number: "cancelled", paid.number: "paid"}
    assert await reserved(catalog["black"]) == 1  # остался резерв только оплаченного
    texts = [t for b, k, t in await queue(session) if k == "text"]
    assert any("автоматично скасовано" in t for t in texts)


async def test_warehouse_assembled_and_missing(session, catalog):
    order = await make_order(session, catalog)
    oid, item_id = order.id, order.items[0].id
    with pytest.raises(WorkflowError, match="лише оплачене"):
        await workflow.mark_assembled(session, oid, KEEPER)
    await workflow.confirm_payment(session, oid, MANAGER)
    await workflow.report_missing(session, oid, item_id, KEEPER)
    texts = [t for b, k, t in await queue(session) if b == "manager" and k == "text"]
    assert any("немає «PETG Sunlu Black" in t for t in texts)
    o = await workflow.mark_assembled(session, oid, KEEPER)
    assert o.assembled_by == KEEPER
    with pytest.raises(WorkflowError):
        await workflow.mark_assembled(session, oid, KEEPER)


async def test_find_orders(session, catalog):
    order = await make_order(session, catalog, qty=1)
    for q in ("S-000001", "s-000001", "1", "000001", "067 123 45 67", "+380671234567"):
        assert [o.id for o in await workflow.find_orders(session, q)] == [order.id], q
    assert await workflow.find_orders(session, "2") == []
    assert await workflow.find_orders(session, "привіт") == []
