"""CRM: заказы — список, карточка, статусы, оплаты, отгрузки, возвраты, правка."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.crm.audit_view import actor_labels
from app.crm.deps import (
    Page,
    act,
    actor_of,
    back,
    export,
    form_data,
    qty_fields,
    render,
    require,
    s,
    to_date,
    to_decimal,
    to_int,
)
from app.db import get_session
from app.models import (
    DELIVERY_METHODS,
    ORDER_STATUSES,
    PAYMENT_CHANNELS,
    PAYMENT_KINDS,
    PAYMENT_METHODS,
    AuditLog,
    Customer,
    Order,
    Payment,
    Shipment,
    Staff,
    Stock,
)
from app.services import finance, labels, order_edit, stock, workflow
from app.services.audit import audit
from app.services.finance import day_bounds
from app.services.security import check_csrf
from app.services.staff import can
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash

router = APIRouter()


def _filtered(request: Request) -> tuple[Select, dict]:
    qp = request.query_params
    f = {
        "status": qp.get("status", ""),
        "q": qp.get("q", "").strip(),
        "date_from": to_date(qp.get("date_from")),
        "date_to": to_date(qp.get("date_to")),
        "to_ship": qp.get("to_ship") == "1",
    }
    stmt = select(Order)
    if f["status"] in ORDER_STATUSES:
        stmt = stmt.where(Order.status == f["status"])
    if f["to_ship"]:
        stmt = stmt.where(Order.status == "paid")
    if f["q"]:
        q = f["q"]
        conds = [
            Order.number.ilike(f"%{q}%"),
            (Order.recipient_first_name + " " + Order.recipient_last_name).ilike(f"%{q}%"),
        ]
        try:
            conds.append(Order.recipient_phone == normalize_phone(q))
        except InvalidPhone:
            digits = "".join(c for c in q if c.isdigit())
            if len(digits) >= 4:
                conds.append(Order.recipient_phone.like(f"%{digits}%"))
        stmt = stmt.where(or_(*conds))
    if f["date_from"] or f["date_to"]:
        start, end = day_bounds(f["date_from"] or f["date_to"], f["date_to"] or f["date_from"])
        stmt = stmt.where(Order.created_at >= start, Order.created_at < end)
    return stmt, f


@router.get("/orders")
async def orders_list(
    request: Request,
    staff: Staff = Depends(require("orders.view")),
    session: AsyncSession = Depends(get_session),
):
    stmt, f = _filtered(request)
    fmt = request.query_params.get("export")
    if fmt in ("csv", "xlsx"):
        orders = (await session.scalars(stmt.order_by(Order.id.desc()).limit(20000))).all()
        return export(
            fmt,
            "orders",
            ["Номер", "Дата", "Статус", "Клієнт", "Телефон", "Доставка", "Місто", "Відділення", "Оплата",
             "Сума", "Передоплата", "Накладений", "Позицій", "Коментар"],
            [
                [o.number, o.created_at, o.status_label, o.full_name, o.recipient_phone, o.delivery_label,
                 o.city_name, o.branch_name, o.payment_label, o.items_total, o.prepay_amount, o.cod_amount,
                 len(o.items), o.comment]
                for o in orders
            ],
        )  # fmt: skip
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total)
    orders = (await session.scalars(stmt.order_by(Order.id.desc()).offset(page.offset).limit(page.per_page))).all()
    return render(request, "orders.html", staff, orders=orders, f=f, page=page, statuses=ORDER_STATUSES)


async def _order(session: AsyncSession, number: str) -> Order:
    order = await session.scalar(select(Order).where(Order.number == number).execution_options(populate_existing=True))
    if order is None:
        raise HTTPException(status_code=404, detail="Замовлення не знайдено")
    return order


@router.get("/orders/{number}")
async def order_detail(
    number: str,
    request: Request,
    staff: Staff = Depends(require("orders.view")),
    session: AsyncSession = Depends(get_session),
):
    order = await _order(session, number)
    payments = (await session.scalars(select(Payment).where(Payment.order_id == order.id).order_by(Payment.id))).all()
    shipments = (
        await session.scalars(select(Shipment).where(Shipment.order_id == order.id).order_by(Shipment.id))
    ).all()
    history = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.entity == "order", AuditLog.entity_id == order.id)
            .order_by(AuditLog.id.desc())
            .limit(100)
        )
    ).all()
    partners = (await session.scalars(select(Customer).where(Customer.is_partner).order_by(Customer.last_name))).all()
    stocks = {}
    if order.status in ("created", "confirmed", "paid"):
        rows = await session.scalars(select(Stock).where(Stock.variant_id.in_([i.variant_id for i in order.items])))
        stocks = {st.variant_id: st for st in rows.all()}
    return render(
        request,
        "order.html",
        staff,
        order=order,
        money=await finance.order_money(session, order),
        balance=await finance.customer_balance(session, order.customer_id),
        payments=payments,
        shipments=shipments,
        history=history,
        actors=await actor_labels(session, history),
        partners=partners,
        stocks=stocks,
        payment_kinds=PAYMENT_KINDS,
        channels=PAYMENT_CHANNELS,
        delivery_methods=DELIVERY_METHODS,
        payment_methods=PAYMENT_METHODS,
    )


def _url(order: Order) -> str:
    return f"/crm/orders/{order.number}"


@router.post("/orders/{number}/confirm")
async def order_confirm(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    await form_data(request)
    order = await _order(session, number)
    return await act(request, _url(order), workflow.confirm_order(session, order.id, actor_of(staff)),
                     "Замовлення підтверджено, чекаємо оплату")  # fmt: skip


@router.post("/orders/{number}/pay")
async def order_pay(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    """Подтвердить без внесения суммы (наложенный платёж): заказ уходит на склад."""
    await form_data(request)
    order = await _order(session, number)
    return await act(request, _url(order), workflow.confirm_payment(session, order.id, actor_of(staff)),
                     "Оплату підтверджено — замовлення передано на склад")  # fmt: skip


@router.post("/orders/{number}/payment")
async def order_payment(
    number: str, request: Request, staff: Staff = Depends(require("finance.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    order_id, url = order.id, _url(order)
    amount = to_decimal(data.get("amount"))
    paid_on = to_date(data.get("paid_on"))
    if amount is None or paid_on is None:
        flash(request, "Вкажіть суму та дату", "error")
        return back(url)
    also_confirm = data.get("confirm") == "1" and order.can_cancel
    actor = actor_of(staff)
    if also_confirm and not can(staff.role, "orders.edit"):
        flash(request, "Підтвердити оплату (передати на склад) може менеджер або власник", "error")
        return back(url)

    async def run() -> None:
        await finance.add_payment(
            session, kind=s(data, "kind") or "payment", channel=s(data, "channel"), amount=amount,
            paid_on=paid_on, note=s(data, "note"), order_id=order_id, actor=actor, commit=not also_confirm,
        )  # fmt: skip
        if also_confirm:
            await workflow.confirm_payment(session, order_id, actor)

    ok = "Платіж внесено" + (" і оплату підтверджено — замовлення на складі" if also_confirm else "")
    return await act(request, url, run(), ok)


@router.post("/orders/{number}/cancel")
async def order_cancel(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    reason = s(data, "reason") or "Скасовано менеджером"
    return await act(request, _url(order), workflow.cancel_order(session, order.id, actor_of(staff), reason),
                     "Замовлення скасовано, резерв знято")  # fmt: skip


@router.post("/orders/{number}/ship")
async def order_ship(
    number: str, request: Request, staff: Staff = Depends(require("orders.ship")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    qty = qty_fields(data, "ship_")
    return await act(
        request, _url(order),
        stock.ship(session, order.id, qty, actor_of(staff), ttn=s(data, "ttn"), comment=s(data, "comment")),
        "Відвантаження проведено",
    )  # fmt: skip


@router.post("/orders/{number}/close-remainder")
async def order_close_remainder(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    return await act(request, _url(order),
                     stock.close_remainder(session, order.id, s(data, "reason"), actor_of(staff)),
                     "Залишок закрито, замовлення відправлене")  # fmt: skip


@router.post("/orders/{number}/return")
async def order_return(
    number: str, request: Request, staff: Staff = Depends(require("orders.ship")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    return await act(
        request, _url(order),
        stock.return_goods(session, order.id, qty_fields(data, "ret_"), actor_of(staff),
                           restock=data.get("restock") == "1", reason=s(data, "reason")),
        "Повернення оформлено",
    )  # fmt: skip


@router.post("/orders/{number}/items")
async def order_items(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    """Изменение количеств (поля iq_<item_id>; 0 — удалить позицию)."""
    data = await form_data(request)
    order = await _order(session, number)
    order_id, url = order.id, _url(order)
    current = {i.id: i.qty_ordered for i in order.items}
    changes = {}
    for key, value in data.items():
        if key.startswith("iq_"):
            item_id, qty = to_int(key[3:]), to_int(value)
            if item_id in current and qty is not None and qty != current[item_id]:
                changes[item_id] = qty
    if not changes:
        flash(request, "Змін немає", "info")
        return back(url)
    actor = actor_of(staff)

    async def run() -> None:
        # Сначала увеличения (пока есть что удалять), удаления — последними.
        for item_id, qty in sorted(changes.items(), key=lambda kv: kv[1] == 0):
            await order_edit.set_item_qty(session, order_id, item_id, qty, actor)

    return await act(request, url, run(), "Склад замовлення оновлено")


@router.post("/orders/{number}/items/add")
async def order_item_add(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    return await act(request, _url(order),
                     order_edit.add_item(session, order.id, s(data, "sku"), to_int(data.get("qty"), 1) or 0,
                                         actor_of(staff)),
                     "Позицію додано")  # fmt: skip


@router.post("/orders/{number}/recipient")
async def order_recipient(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    url = _url(order)
    try:
        phone = normalize_phone(s(data, "phone"))
    except InvalidPhone:
        flash(request, "Невірний номер телефону", "error")
        return back(url)
    rd = order_edit.RecipientData(
        first_name=s(data, "first_name"), last_name=s(data, "last_name"), phone=phone,
        delivery_method=s(data, "delivery_method"), city_name=s(data, "city_name"),
        branch_name=s(data, "branch_name"), payment_method=s(data, "payment_method") or None,
        comment=s(data, "comment"),
    )  # fmt: skip
    return await act(request, url, order_edit.update_recipient(session, order.id, rd, actor_of(staff)),
                     "Дані отримувача збережено")  # fmt: skip


@router.post("/orders/{number}/meta")
async def order_meta(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    data = await form_data(request)
    order = await _order(session, number)
    return await act(request, _url(order),
                     order_edit.set_note_and_partner(session, order.id, s(data, "internal_note"),
                                                     to_int(data.get("partner_id")), actor_of(staff)),
                     "Збережено")  # fmt: skip


@router.post("/shipments/{shipment_id}/ttn")
async def shipment_ttn(
    shipment_id: int, request: Request, staff: Staff = Depends(require("orders.ship")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    """ТТН вручную (до автосоздания через API Нової Пошти)."""
    data = await form_data(request)
    shipment = await session.get(Shipment, shipment_id)
    if shipment is None or shipment.kind != "shipment":
        raise HTTPException(status_code=404, detail="Відвантаження не знайдено")
    ttn = "".join(c for c in s(data, "ttn") if c.isdigit())
    if ttn and not 10 <= len(ttn) <= 20:
        flash(request, "ТТН має містити 10–20 цифр", "error")
        return back(_url(shipment.order))
    old = shipment.ttn
    shipment.ttn = ttn
    audit(session, action="shipment.ttn", entity="order", entity_id=shipment.order_id, actor_type="user",
          actor_id=staff.id, source="crm", data={"shipment": shipment.label, "from": old, "to": ttn})  # fmt: skip
    url = _url(shipment.order)
    await session.commit()
    flash(request, "ТТН збережено", "ok")
    return back(url)


@router.post("/orders/{number}/label")
async def order_label(
    number: str, request: Request, staff: Staff = Depends(require("orders.edit")),
    session: AsyncSession = Depends(get_session),
):  # fmt: skip
    """ТТН и файл наклейки после оплаты → кладовщику в бот вместе со списком «що пакувати»."""
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    order = await _order(session, number)
    upload = form.get("file")
    body, name = None, ""
    if upload is not None and not isinstance(upload, str) and upload.filename:
        body = await upload.read(get_settings().label_max_bytes + 1)
        name = upload.filename
    return await act(
        request, _url(order),
        labels.set_label(session, order.id, str(form.get("ttn") or ""), actor_of(staff), body=body, file_name=name),
        "ТТН і наліпку збережено — кладовщик отримає їх у боті",
    )  # fmt: skip


@router.get("/orders/{number}/label")
async def order_label_file(
    number: str, staff: Staff = Depends(require("orders.view")), session: AsyncSession = Depends(get_session)
):
    order = await _order(session, number)
    path = labels.label_file(order)
    if path is None:
        raise HTTPException(status_code=404, detail="Файл наліпки не знайдено")
    ext = path.suffix.lstrip(".")
    return FileResponse(
        path,
        media_type=labels.CONTENT_TYPES.get(ext, "application/octet-stream"),
        filename=labels.download_name(order),
        content_disposition_type="inline",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
