import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import Account, StockSubscription, Variant
from app.services import catalog
from app.services.audit import audit
from app.services.auth import check_csrf, current_account
from app.services.availability import availability
from app.services.pricing import unit_price
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash, render

router = APIRouter()


@router.get("/")
async def home(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    cards = await catalog.product_cards(session, f=catalog.Filters(in_stock=True))
    return await render(request, "index.html", session, account, cards=cards[:12])


@router.get("/catalog/{slug}")
async def category_page(
    slug: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    category = await catalog.category_by_slug(session, slug)
    if category is None:
        raise HTTPException(404)
    f = catalog.Filters.from_query(request.query_params)
    cards = await catalog.product_cards(session, category_id=category.id, f=f)
    return await render(
        request,
        "category.html",
        session,
        account,
        category=category,
        cards=cards,
        filters=f,
        facets=await catalog.facets(session, category.id),
        noindex=f.active or "sort" in request.query_params,
    )


@router.get("/search")
async def search(
    request: Request,
    q: str = "",
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    q = " ".join(q.split())[:80]
    cards = await catalog.product_cards(session, search=q) if len(q) >= 2 else []
    return await render(request, "search.html", session, account, q=q, cards=cards, noindex=True)


@router.get("/product/{slug}")
async def product_page(
    slug: str,
    request: Request,
    sku: str | None = None,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    product = await catalog.product_by_slug(session, slug)
    variants = [v for v in product.variants if v.is_active] if product else []
    if not variants:
        raise HTTPException(404)
    selected = next((v for v in variants if v.sku == sku), None)
    if selected is None:
        selected = next((v for v in variants if availability(v).can_buy), variants[0])
    avail = availability(selected)
    price = unit_price(selected, account)
    settings = get_settings()
    canonical = f"{settings.site_url}/product/{product.slug}"

    offers = []
    for v in variants:
        offers.append(
            {
                "@type": "Offer",
                "sku": v.sku,
                "price": f"{v.price:.2f}",
                "priceCurrency": "UAH",
                "availability": availability(v).schema_org,
                "url": f"{canonical}?sku={v.sku}",
            }
        )
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product.name,
        "description": product.description[:500] or product.name,
        "sku": selected.sku,
        "category": product.category.name,
        "offers": offers,
    }
    if product.brand:
        json_ld["brand"] = {"@type": "Brand", "name": product.brand.name}
    image = selected.image or product.image
    if image:
        json_ld["image"] = image if image.startswith("http") else f"{settings.site_url}{image}"

    return await render(
        request,
        "product.html",
        session,
        account,
        product=product,
        variant=selected,
        avail=avail,
        price=price,
        retail_price=unit_price(selected, None),
        options=catalog.option_groups(variants, selected),
        image=image,
        json_ld=json.dumps(json_ld, ensure_ascii=False).replace("</", "<\\/"),
        canonical=canonical,
    )


@router.post("/subscribe")
async def subscribe(
    request: Request,
    variant_id: int = Form(...),
    contact: str = Form(""),
    csrf_token: str = Form(""),
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    """«Повідомити про появу»: телефон, email или @telegram."""
    check_csrf(request, csrf_token)
    variant = await session.get(Variant, variant_id)
    if variant is None or not variant.is_active:
        raise HTTPException(404)
    back = f"/product/{variant.product.slug}?sku={variant.sku}"
    contact = contact.strip()[:120]
    try:
        if contact.startswith("@") and len(contact) > 3:
            pass
        elif "@" in contact and "." in contact.split("@")[-1]:
            contact = contact.lower()
        else:
            contact = normalize_phone(contact)
    except InvalidPhone:
        flash(request, "Вкажіть телефон, email або @нік у Telegram", "error")
        return RedirectResponse(back, status_code=303)
    await session.execute(
        pg_insert(StockSubscription)
        .values(variant_id=variant.id, contact=contact, account_id=account.id if account else None)
        .on_conflict_do_nothing(
            index_elements=[StockSubscription.variant_id, StockSubscription.contact],
            index_where=StockSubscription.notified_at.is_(None),
        )
    )
    audit(
        session,
        action="stock.subscribe",
        entity="variant",
        entity_id=variant.id,
        request=request,
        actor_type="account" if account else "customer",
        actor_id=account.id if account else None,
    )
    await session.commit()
    flash(request, "Дякуємо! Повідомимо, щойно товар з'явиться.", "ok")
    return RedirectResponse(back, status_code=303)


@router.get("/delivery-payment")
async def delivery_payment(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    return await render(request, "delivery_payment.html", session, account)


@router.get("/privacy")
async def privacy(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    return await render(request, "privacy.html", session, account)


@router.get("/healthz", include_in_schema=False)
async def healthz(session: AsyncSession = Depends(get_session)):
    await session.execute(select(1))
    return {"status": "ok"}
