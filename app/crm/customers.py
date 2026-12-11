"""CRM: клиенты и партнёры."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import Page, actor_of, back, export, form_data, render, require, s, to_decimal
from app.db import get_session
from app.models import PAYMENT_CHANNELS, Customer, Order, Payment, Staff
from app.services import finance
from app.services.audit import audit
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash

router = APIRouter()


@router.get("/customers")
async def customers_list(
    request: Request, staff: Staff = Depends(require("customers.view")), session: AsyncSession = Depends(get_session)
):
    qp = request.query_params
    q, partners = qp.get("q", "").strip(), qp.get("partners") == "1"
    orders_count = (
        select(Order.customer_id, func.count().label("n"), func.max(Order.created_at).label("last"))
        .where(Order.status != "cancelled")
        .group_by(Order.customer_id)
        .subquery()
    )
    stmt = select(Customer, orders_count.c.n, orders_count.c.last).outerjoin(
        orders_count, orders_count.c.customer_id == Customer.id
    )
    if q:
        like = f"%{q}%"
        conds = [(Customer.first_name + " " + Customer.last_name).ilike(like), Customer.note.ilike(like)]
        digits = "".join(c for c in q if c.isdigit())
        if len(digits) >= 4:
            conds.append(Customer.phone.like(f"%{digits[-9:]}%"))
        stmt = stmt.where(or_(*conds))
    if partners:
        stmt = stmt.where(Customer.is_partner)
    stmt = stmt.order_by(orders_count.c.last.desc().nulls_last(), Customer.id.desc())
    fmt = qp.get("export")
    if fmt in ("csv", "xlsx"):
        rows = (await session.execute(stmt.limit(50000))).all()
        return export(
            fmt,
            "customers",
            ["Телефон", "Ім'я", "Прізвище", "Замовлень", "Останнє", "Партнер", "Комісія %", "Нотатка"],
            [[c.phone, c.first_name, c.last_name, n or 0, last, c.is_partner, c.commission_percent, c.note]
             for c, n, last in rows],
        )  # fmt: skip
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total)
    rows = (await session.execute(stmt.offset(page.offset).limit(page.per_page))).all()
    return render(request, "customers.html", staff, rows=rows, q=q, partners=partners, page=page)


@router.post("/customers/new")
async def customer_create(
    request: Request, staff: Staff = Depends(require("customers.edit")), session: AsyncSession = Depends(get_session)
):
    """Ручное добавление — например, партнёр, у которого ещё нет своих заказов."""
    data = await form_data(request)
    try:
        phone = normalize_phone(s(data, "phone"))
    except InvalidPhone:
        flash(request, "Невірний номер телефону", "error")
        return back("/crm/customers")
    existing = await session.scalar(select(Customer).where(Customer.phone == phone))
    if existing:
        flash(request, "Клієнт з таким телефоном уже є", "info")
        return back(f"/crm/customers/{existing.id}")
    c = Customer(phone=phone, first_name=s(data, "first_name"), last_name=s(data, "last_name"),
                 is_partner=data.get("is_partner") == "1", note="")  # fmt: skip
    session.add(c)
    await session.flush()
    a = actor_of(staff)
    audit(session, action="customer.created", entity="customer", entity_id=c.id, actor_type=a.type, actor_id=a.id,
          source=a.source, data={"phone": phone})  # fmt: skip
    cid = c.id
    await session.commit()
    return back(f"/crm/customers/{cid}")


async def _customer(session: AsyncSession, customer_id: int) -> Customer:
    c = await session.get(Customer, customer_id, populate_existing=True)
    if c is None:
        raise HTTPException(status_code=404, detail="Клієнта не знайдено")
    return c


@router.get("/customers/{customer_id}")
async def customer_detail(
    customer_id: int,
    request: Request,
    staff: Staff = Depends(require("customers.view")),
    session: AsyncSession = Depends(get_session),
):
    c = await _customer(session, customer_id)
    orders = (
        await session.scalars(select(Order).where(Order.customer_id == c.id).order_by(Order.id.desc()).limit(200))
    ).all()
    payments = (
        await session.scalars(select(Payment).where(Payment.customer_id == c.id).order_by(Payment.id.desc()))
    ).all()
    ctx: dict = {}
    if c.is_partner or c.commission_percent:
        ctx["commission"] = await finance.partner_commission(session, c.id)
        ctx["partner_orders"] = (
            await session.scalars(select(Order).where(Order.partner_id == c.id).order_by(Order.id.desc()).limit(200))
        ).all()
    return render(
        request, "customer.html", staff, c=c, orders=orders, payments=payments,
        balance=await finance.customer_balance(session, c.id), channels=PAYMENT_CHANNELS, **ctx,
    )  # fmt: skip


@router.post("/customers/{customer_id}")
async def customer_update(
    customer_id: int,
    request: Request,
    staff: Staff = Depends(require("customers.edit")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    c = await _customer(session, customer_id)
    url = f"/crm/customers/{customer_id}"
    percent = to_decimal(data.get("commission_percent") or "0")
    if percent is None or not 0 <= percent <= 50:
        flash(request, "Комісія: від 0 до 50 %", "error")
        return back(url)
    before = {"partner": c.is_partner, "percent": str(c.commission_percent)}
    c.first_name, c.last_name = s(data, "first_name"), s(data, "last_name")
    c.note = s(data, "note")
    c.is_partner = data.get("is_partner") == "1"
    c.commission_percent = percent
    a = actor_of(staff)
    audit(session, action="customer.updated", entity="customer", entity_id=c.id, actor_type=a.type, actor_id=a.id,
          source=a.source, data={"before": before, "partner": c.is_partner, "percent": str(percent)})  # fmt: skip
    await session.commit()
    flash(request, "Збережено. Новий % партнера діє для замовлень, де партнера призначено після зміни.", "ok")
    return back(url)
