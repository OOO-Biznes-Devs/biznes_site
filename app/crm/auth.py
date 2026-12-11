"""Вход в CRM и главная."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import SESSION_KEY, back, current_staff, form_data, render, s, safe_next
from app.db import get_session
from app.models import Order, OrderItem, Staff, Stock, Variant
from app.services.audit import audit, client_ip
from app.services.finance import cod_pending
from app.services.staff import authenticate

router = APIRouter()
# Главная /crm — без префикса (у пустого пути с префиксом FastAPI ругается).
home_router = APIRouter(include_in_schema=False)

# Простая защита от перебора (дополнительно к limit_req в nginx): 5 ошибок за 15 минут.
_FAILS: dict[str, deque[float]] = defaultdict(deque)
_MAX_FAILS, _WINDOW_S = 5, 15 * 60


def _blocked(key: str) -> bool:
    q = _FAILS[key]
    now = time.monotonic()
    while q and now - q[0] > _WINDOW_S:
        q.popleft()
    return len(q) >= _MAX_FAILS


@router.get("/login")
async def login_form(request: Request):
    return render(request, "login.html", None, next=safe_next(request.query_params.get("next")))


@router.post("/login")
async def login(request: Request, session: AsyncSession = Depends(get_session)):
    data = await form_data(request)
    login_name, password = s(data, "login").lower(), str(data.get("password") or "")
    nxt = safe_next(s(data, "next"))
    key = f"{client_ip(request)}|{login_name}"
    if _blocked(key):
        return render(request, "login.html", None, 429, next=nxt, error="Забагато спроб. Спробуйте через 15 хвилин.")
    staff = await authenticate(session, login_name, password)
    if staff is None:
        _FAILS[key].append(time.monotonic())
        audit(
            session,
            action="crm.login_failed",
            entity="staff",
            actor_type="system",
            data={"login": login_name},
            source="crm",
            request=request,
        )
        await session.commit()
        return render(request, "login.html", None, 401, next=nxt, error="Невірний логін або пароль")
    _FAILS.pop(key, None)
    staff.last_login_at = datetime.now(UTC)
    audit(
        session,
        action="crm.login",
        entity="staff",
        entity_id=staff.id,
        actor_type="user",
        actor_id=staff.id,
        source="crm",
        request=request,
    )
    await session.commit()
    # Новый словарь сессии CRM; корзину покупателя (если есть) не трогаем.
    request.session[SESSION_KEY] = {"id": staff.id, "v": staff.session_version, "ts": int(time.time())}
    return back(nxt)


@router.post("/logout")
async def logout(request: Request):
    await form_data(request)
    request.session.pop(SESSION_KEY, None)
    return back("/crm/login")


@home_router.get("/crm")
async def dashboard(
    request: Request, staff: Staff = Depends(current_staff), session: AsyncSession = Depends(get_session)
):
    counts = dict((await session.execute(select(Order.status, func.count()).group_by(Order.status))).all())
    since = datetime.now(UTC) - timedelta(days=1)
    new_today = await session.scalar(select(func.count()).select_from(Order).where(Order.created_at >= since))
    to_ship = await session.scalar(
        select(func.count(func.distinct(Order.id)))
        .join(OrderItem, OrderItem.order_id == Order.id)
        .where(Order.status == "paid", OrderItem.qty_shipped < OrderItem.qty_ordered)
    )
    backorders = (
        await session.scalars(
            select(Order).where(Order.has_backorder, Order.status.in_(("created", "confirmed", "paid"))).limit(20)
        )
    ).all()
    low = (
        (
            await session.scalars(
                select(Variant)
                .join(Stock, Stock.variant_id == Variant.id)
                .where(Variant.is_active, (Stock.on_hand - Stock.reserved) <= 2)
                .order_by(Stock.on_hand - Stock.reserved, Variant.sku)
                .limit(15)
            )
        )
        .unique()
        .all()
    )
    cod = await cod_pending(session, limit=500)
    return render(
        request,
        "dashboard.html",
        staff,
        counts=counts,
        new_today=new_today,
        to_ship=to_ship,
        backorders=backorders,
        low=low,
        cod_count=len(cod),
        cod_sum=sum((r.missing for r in cod), start=0),
    )
