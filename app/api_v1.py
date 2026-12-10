"""REST API v1 (только чтение) для интеграций: товары, остатки, заказы, клиенты.

Авторизация: заголовок `Authorization: Bearer <токен>`; токены — в .env (API_TOKENS).
Документация: /api/v1/docs.
"""

from __future__ import annotations

import hmac
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import ORDER_STATUSES, Customer, Order, Product, Variant
from app.services.utils import InvalidPhone, normalize_phone

bearer = HTTPBearer(auto_error=False)


def api_client(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
    tokens = get_settings().api_token_map
    if creds is not None:
        for token, name in tokens.items():
            if hmac.compare_digest(token.encode(), creds.credentials.encode()):
                return name
    raise HTTPException(status_code=401, detail="Невірний або відсутній токен", headers={"WWW-Authenticate": "Bearer"})


api = FastAPI(
    title="Shop API",
    version="1",
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
    dependencies=[Depends(api_client)],
)


def _num(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def _variant(v: Variant) -> dict[str, Any]:
    st = v.stock
    return {
        "id": v.id,
        "sku": v.sku,
        "title": v.title,
        "color": v.color_name,
        "color_hex": v.color_hex,
        "diameter_mm": _num(v.diameter_mm),
        "weight_g": v.weight_g,
        "price": _num(v.price),
        "price_wholesale": _num(v.price_wholesale),
        "allow_preorder": v.allow_preorder,
        "is_active": v.is_active,
        "on_hand": st.on_hand if st else 0,
        "reserved": st.reserved if st else 0,
        "available": st.available if st else 0,
    }


def _order(o: Order, full: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "number": o.number,
        "status": o.status,
        "status_label": o.status_label,
        "created_at": o.created_at.isoformat(),
        "customer": {"name": o.full_name, "phone": o.recipient_phone},
        "delivery": {"method": o.delivery_method, "city": o.city_name, "branch": o.branch_name},
        "payment_method": o.payment_method,
        "items_total": _num(o.items_total),
        "prepay_amount": _num(o.prepay_amount),
        "cod_amount": _num(o.cod_amount),
    }
    if full:
        data["comment"] = o.comment
        data["items"] = [
            {
                "sku": i.sku,
                "title": i.title,
                "price": _num(i.price),
                "qty_ordered": i.qty_ordered,
                "qty_shipped": i.qty_shipped,
                "qty_remaining": i.qty_remaining,
                "qty_reserved": i.qty_reserved,
                "qty_returned": i.qty_returned,
            }
            for i in o.items
        ]
    return data


@api.get("/products", summary="Товари з варіантами та залишками")
async def products(active_only: bool = True, session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    stmt = select(Product).order_by(Product.id)
    if active_only:
        stmt = stmt.where(Product.is_active)
    rows = (await session.scalars(stmt)).unique().all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "slug": p.slug,
            "category": p.category.name,
            "brand": p.brand.name if p.brand else None,
            "is_active": p.is_active,
            "variants": [_variant(v) for v in p.variants if v.is_active or not active_only],
        }
        for p in rows
    ]


@api.get("/stock", summary="Залишки по артикулах")
async def stock(session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    rows = (await session.scalars(select(Variant).order_by(Variant.sku))).unique().all()
    return [
        {"sku": v.sku, "on_hand": d["on_hand"], "reserved": d["reserved"], "available": d["available"]}
        for v in rows
        for d in [_variant(v)]
    ]


@api.get("/orders", summary="Замовлення (нові першими)")
async def orders(
    status: str | None = Query(None, description=", ".join(ORDER_STATUSES)),
    since: datetime | None = Query(None, description="створені після (ISO 8601)"),
    limit: int = Query(100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    stmt = select(Order).order_by(Order.id.desc()).limit(limit)
    if status:
        if status not in ORDER_STATUSES:
            raise HTTPException(status_code=422, detail="Невідомий статус")
        stmt = stmt.where(Order.status == status)
    if since:
        stmt = stmt.where(Order.created_at > since)
    return [_order(o) for o in (await session.scalars(stmt)).all()]


@api.get("/orders/{number}", summary="Замовлення з позиціями")
async def order(number: str, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    o = await session.scalar(select(Order).where(Order.number == number.upper()))
    if o is None:
        raise HTTPException(status_code=404, detail="Замовлення не знайдено")
    return _order(o, full=True)


@api.get("/customers", summary="Пошук клієнта за телефоном")
async def customers(phone: str, session: AsyncSession = Depends(get_session)) -> list[dict[str, Any]]:
    try:
        normalized = normalize_phone(phone)
    except InvalidPhone:
        raise HTTPException(status_code=422, detail="Невірний телефон") from None
    c = await session.scalar(select(Customer).where(Customer.phone == normalized))
    if c is None:
        return []
    return [{"id": c.id, "phone": c.phone, "name": c.full_name, "is_partner": c.is_partner}]


@api.middleware("http")
async def no_store(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response
