"""CRM: журнал действий и сотрудники (только владелец)."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import Page, actor_of, back, export, form_data, render, require, s, to_date, to_int
from app.db import get_session
from app.models import STAFF_ROLES, AuditLog, Customer, Staff
from app.services.audit import audit
from app.services.finance import day_bounds
from app.services.staff import StaffError, create_staff, set_password
from app.web import flash

router = APIRouter()


async def actor_labels(session: AsyncSession, entries: Sequence[AuditLog]) -> dict[int, str]:
    """{audit_log.id: «кто»} — имя сотрудника CRM, сотрудника из бота (по Telegram ID) или клиента."""
    user_ids = {e.actor_id for e in entries if e.actor_type == "user" and e.actor_id}
    tg_ids = {e.actor_id for e in entries if e.actor_type == "staff" and e.actor_id}
    cust_ids = {e.actor_id for e in entries if e.actor_type == "customer" and e.actor_id}
    users = {
        st.id: st.name for st in (await session.scalars(select(Staff).where(Staff.id.in_(user_ids)))).all()
    } if user_ids else {}  # fmt: skip
    tgs = {
        st.telegram_id: st.name
        for st in (await session.scalars(select(Staff).where(Staff.telegram_id.in_(tg_ids)))).all()
    } if tg_ids else {}  # fmt: skip
    custs = {
        c.id: c.full_name for c in (await session.scalars(select(Customer).where(Customer.id.in_(cust_ids)))).all()
    } if cust_ids else {}  # fmt: skip
    out: dict[int, str] = {}
    for e in entries:
        if e.actor_type == "user":
            out[e.id] = users.get(e.actor_id or 0, f"співробітник #{e.actor_id}")
        elif e.actor_type == "staff":
            out[e.id] = (tgs.get(e.actor_id) or f"TG {e.actor_id}") + " (бот)"
        elif e.actor_type == "customer":
            out[e.id] = "клієнт " + custs.get(e.actor_id or 0, "")
        elif e.actor_type == "api":
            out[e.id] = "API"
        else:
            out[e.id] = "система"
    return out


@router.get("/audit")
async def audit_list(
    request: Request,
    staff: Staff = Depends(require("audit.view")),
    session: AsyncSession = Depends(get_session),
):
    qp = request.query_params
    f = {
        "action": qp.get("action", "").strip(),
        "entity": qp.get("entity", "").strip(),
        "entity_id": to_int(qp.get("entity_id")),
        "date_from": to_date(qp.get("date_from")),
        "date_to": to_date(qp.get("date_to")),
    }
    stmt = select(AuditLog)
    if f["action"]:
        stmt = stmt.where(AuditLog.action.ilike(f"{f['action']}%"))
    if f["entity"]:
        stmt = stmt.where(AuditLog.entity == f["entity"])
    if f["entity_id"] is not None:
        stmt = stmt.where(AuditLog.entity_id == f["entity_id"])
    if f["date_from"] or f["date_to"]:
        start, end = day_bounds(f["date_from"] or f["date_to"], f["date_to"] or f["date_from"])
        stmt = stmt.where(AuditLog.created_at >= start, AuditLog.created_at < end)
    fmt = qp.get("export")
    if fmt in ("csv", "xlsx"):
        rows = (await session.scalars(stmt.order_by(AuditLog.id.desc()).limit(50000))).all()
        labels = await actor_labels(session, rows)
        return export(
            fmt,
            "audit",
            ["Час", "Хто", "Дія", "Об'єкт", "ID", "Джерело", "IP", "Дані"],
            [[e.created_at, labels[e.id], e.action, e.entity, e.entity_id, e.source, e.ip, str(e.data)] for e in rows],
        )
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total, per_page=100)
    rows = (await session.scalars(stmt.order_by(AuditLog.id.desc()).offset(page.offset).limit(page.per_page))).all()
    return render(request, "audit.html", staff, rows=rows, actors=await actor_labels(session, rows), f=f, page=page)


# ------------------------------------------------------------------ сотрудники


@router.get("/staff")
async def staff_list(
    request: Request, staff: Staff = Depends(require("staff.edit")), session: AsyncSession = Depends(get_session)
):
    people = (await session.scalars(select(Staff).order_by(Staff.is_active.desc(), Staff.name))).all()
    return render(request, "staff.html", staff, people=people, roles=STAFF_ROLES)


def _tg(value: str) -> int | None:
    tg = to_int(value)
    return tg if tg and tg > 0 else None


@router.post("/staff")
async def staff_create(
    request: Request, staff: Staff = Depends(require("staff.edit")), session: AsyncSession = Depends(get_session)
):
    data = await form_data(request)
    try:
        new = await create_staff(
            session,
            login=s(data, "login"),
            name=s(data, "name"),
            role=s(data, "role"),
            password=str(data.get("password") or ""),
            telegram_id=_tg(s(data, "telegram_id")),
        )
    except StaffError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back("/crm/staff")
    a = actor_of(staff)
    audit(session, action="staff.created", entity="staff", entity_id=new.id, actor_type=a.type, actor_id=a.id,
          source=a.source, data={"login": new.login, "role": new.role}, request=request)  # fmt: skip
    await session.commit()
    flash(request, f"Співробітника «{new.name}» додано", "ok")
    return back("/crm/staff")


@router.post("/staff/{staff_id}")
async def staff_update(
    staff_id: int,
    request: Request,
    staff: Staff = Depends(require("staff.edit")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    person = await session.get(Staff, staff_id)
    if person is None:
        raise HTTPException(status_code=404, detail="Співробітника не знайдено")
    role, active = s(data, "role"), data.get("is_active") == "1"
    if person.id == staff.id and (role != "owner" or not active):
        flash(request, "Не можна забрати права власника або заблокувати себе", "error")
        return back("/crm/staff")
    if role not in STAFF_ROLES:
        flash(request, "Невідома роль", "error")
        return back("/crm/staff")
    tg = _tg(s(data, "telegram_id"))
    if tg and await session.scalar(select(Staff.id).where(Staff.telegram_id == tg, Staff.id != person.id)):
        flash(request, "Цей Telegram ID уже прив'язаний до іншого співробітника", "error")
        return back("/crm/staff")
    changes = {}
    if (role, active, tg) != (person.role, person.is_active, person.telegram_id):
        changes = {"role": role, "is_active": active, "telegram_id": tg}
        if not active or role != person.role:
            person.session_version += 1  # перелогин с новыми правами
        person.role, person.is_active, person.telegram_id = role, active, tg
    person.name = s(data, "name") or person.name
    password = str(data.get("password") or "")
    try:
        if password:
            set_password(person, password)
            changes["password"] = "changed"
    except StaffError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back("/crm/staff")
    a = actor_of(staff)
    audit(session, action="staff.updated", entity="staff", entity_id=person.id, actor_type=a.type, actor_id=a.id,
          source=a.source, data=changes, request=request)  # fmt: skip
    await session.commit()
    flash(request, "Збережено", "ok")
    return back("/crm/staff")
