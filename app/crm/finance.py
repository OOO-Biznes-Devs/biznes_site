"""CRM: платежи, наложенный платёж, отчёт о проданных позициях."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import (
    Page,
    act,
    actor_of,
    back,
    export,
    form_data,
    render,
    require,
    s,
    safe_next,
    to_date,
    to_decimal,
    to_int,
)
from app.db import get_session
from app.models import PAYMENT_CHANNELS, PAYMENT_KINDS, Order, Payment, Staff
from app.services import finance
from app.services.finance import TZ
from app.web import flash

router = APIRouter()


def _period(request: Request, days: int = 30) -> tuple[date, date]:
    today = datetime.now(TZ).date()
    date_to = to_date(request.query_params.get("date_to"), today) or today
    date_from = to_date(request.query_params.get("date_from"), date_to - timedelta(days=days - 1)) or date_to
    if date_from > date_to:
        date_from, date_to = date_to, date_from
    return date_from, date_to


@router.get("/finance")
async def payments_list(
    request: Request, staff: Staff = Depends(require("finance.view")), session: AsyncSession = Depends(get_session)
):
    date_from, date_to = _period(request)
    kind, channel = request.query_params.get("kind", ""), request.query_params.get("channel", "")
    stmt = select(Payment).where(Payment.paid_on >= date_from, Payment.paid_on <= date_to)
    if kind in PAYMENT_KINDS:
        stmt = stmt.where(Payment.kind == kind)
    if channel in PAYMENT_CHANNELS:
        stmt = stmt.where(Payment.channel == channel)
    stmt = stmt.order_by(Payment.paid_on.desc(), Payment.id.desc())
    fmt = request.query_params.get("export")
    if fmt in ("csv", "xlsx"):
        rows = (await session.scalars(stmt.limit(100000))).unique().all()
        return export(
            fmt,
            "payments",
            ["Дата", "Тип", "Спосіб", "Сума", "Замовлення", "Клієнт", "Телефон", "Коментар", "Вніс"],
            [
                [p.paid_on, p.kind_label, p.channel_label, p.signed_amount, p.order.number if p.order else "",
                 p.customer.full_name if p.customer else "", p.customer.phone if p.customer else "", p.note,
                 p.staff.name if p.staff else ""]
                for p in rows
            ],
        )  # fmt: skip
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total, per_page=100)
    rows = (await session.scalars(stmt.offset(page.offset).limit(page.per_page))).unique().all()
    summary = await finance.payments_summary(session, date_from, date_to)
    by_kind = {k: sum((v for (kk, _), v in summary.items() if kk == k), start=0) for k in PAYMENT_KINDS}
    by_channel = {
        c: sum((v if k != "refund" and k != "payout" else -v for (k, cc), v in summary.items() if cc == c), start=0)
        for c in PAYMENT_CHANNELS
    }
    return render(
        request, "payments.html", staff, rows=rows, page=page, date_from=date_from, date_to=date_to, kind=kind,
        channel=channel, kinds=PAYMENT_KINDS, channels=PAYMENT_CHANNELS, by_kind=by_kind, by_channel=by_channel,
    )  # fmt: skip


@router.post("/finance/payments")
async def payment_add(
    request: Request, staff: Staff = Depends(require("finance.edit")), session: AsyncSession = Depends(get_session)
):
    """Платёж без привязки к странице заказа: по номеру заказа или клиенту (выплата партнёру)."""
    data = await form_data(request)
    url = safe_next(s(data, "back"), "/crm/finance")
    order_id = None
    number = s(data, "order_number").upper()
    if number:
        order_id = await session.scalar(select(Order.id).where(Order.number == number))
        if order_id is None:
            flash(request, f"Замовлення {number} не знайдено", "error")
            return back(url)
    amount, paid_on = to_decimal(data.get("amount")), to_date(data.get("paid_on"))
    if amount is None or paid_on is None:
        flash(request, "Вкажіть суму та дату", "error")
        return back(url)
    return await act(
        request, url,
        finance.add_payment(session, kind=s(data, "kind"), channel=s(data, "channel"), amount=amount,
                            paid_on=paid_on, order_id=order_id, customer_id=to_int(data.get("customer_id")),
                            note=s(data, "note"), actor=actor_of(staff)),
        "Платіж внесено",
    )  # fmt: skip


@router.post("/finance/payments/{payment_id}/delete")
async def payment_delete(
    payment_id: int,
    request: Request,
    staff: Staff = Depends(require("finance.delete")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    url = safe_next(s(data, "back"), "/crm/finance")
    return await act(request, url, finance.delete_payment(session, payment_id, s(data, "reason"), actor_of(staff)),
                     "Платіж видалено (запис збережено в журналі)")  # fmt: skip


@router.get("/finance/report")
async def sales_report(
    request: Request, staff: Staff = Depends(require("finance.view")), session: AsyncSession = Depends(get_session)
):
    date_from, date_to = _period(request)
    rows = await finance.sales_report(session, date_from, date_to)
    fmt = request.query_params.get("export")
    if fmt in ("csv", "xlsx"):
        return export(
            fmt,
            f"sales-{date_from}-{date_to}",
            ["Артикул", "Товар", "Відвантажено", "Повернуто", "Продано", "Сума, грн"],
            [[r.sku, r.title, r.shipped, r.returned, r.net, r.amount] for r in rows],
        )
    return render(
        request, "report.html", staff, rows=rows, date_from=date_from, date_to=date_to,
        total_qty=sum(r.net for r in rows), total_amount=sum((r.amount for r in rows), start=0),
    )  # fmt: skip


@router.get("/finance/cod")
async def cod_list(
    request: Request, staff: Staff = Depends(require("finance.view")), session: AsyncSession = Depends(get_session)
):
    rows = await finance.cod_pending(session)
    return render(request, "cod.html", staff, rows=rows, channels=PAYMENT_CHANNELS)
