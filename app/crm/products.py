"""CRM: карточки товаров и варианты (SKU)."""

from __future__ import annotations

import re
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import Page, actor_of, back, form_data, render, require, s, to_decimal, to_int
from app.db import get_session
from app.models import Brand, Category, Product, Staff, Stock, Variant
from app.services.audit import audit
from app.services.utils import money, slugify
from app.web import flash

router = APIRouter()

HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
SKU_RE = re.compile(r"^[A-Za-z0-9._\-/]{2,64}$")


class FormError(ValueError):
    pass


async def _unique_slug(session: AsyncSession, model, base: str, exclude_id: int | None = None) -> str:
    base = slugify(base) or "item"
    slug, n = base, 2
    while True:
        stmt = select(model.id).where(model.slug == slug)
        if exclude_id:
            stmt = stmt.where(model.id != exclude_id)
        if not await session.scalar(stmt):
            return slug
        slug, n = f"{base}-{n}", n + 1


async def _category(session: AsyncSession, data: dict) -> Category:
    new_name = s(data, "new_category")
    if new_name:
        cat = await session.scalar(select(Category).where(func.lower(Category.name) == new_name.lower()))
        if cat is None:
            cat = Category(
                name=new_name, slug=await _unique_slug(session, Category, new_name), description="", sort=100,
                is_active=True,
            )  # fmt: skip
            session.add(cat)
            await session.flush()
        return cat
    cat = await session.get(Category, to_int(data.get("category_id")) or 0)
    if cat is None:
        raise FormError("Оберіть категорію")
    return cat


async def _brand(session: AsyncSession, name: str) -> Brand | None:
    if not name:
        return None
    brand = await session.scalar(select(Brand).where(func.lower(Brand.name) == name.lower()))
    if brand is None:
        brand = Brand(name=name, slug=await _unique_slug(session, Brand, name))
        session.add(brand)
        await session.flush()
    return brand


def _audit(session: AsyncSession, staff: Staff, action: str, entity: str, entity_id: int, data: dict) -> None:
    a = actor_of(staff)
    audit(session, action=action, entity=entity, entity_id=entity_id, actor_type=a.type, actor_id=a.id,
          source=a.source, data=data)  # fmt: skip


@router.get("/products")
async def products_list(
    request: Request, staff: Staff = Depends(require("products.view")), session: AsyncSession = Depends(get_session)
):
    q = request.query_params.get("q", "").strip()
    cat = to_int(request.query_params.get("category"))
    stmt = select(Product)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            or_(Product.name.ilike(like), Product.id.in_(select(Variant.product_id).where(Variant.sku.ilike(like))))
        )
    if cat:
        stmt = stmt.where(Product.category_id == cat)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total)
    rows = (await session.scalars(stmt.order_by(Product.name).offset(page.offset).limit(page.per_page))).unique().all()
    categories = (await session.scalars(select(Category).order_by(Category.sort, Category.name))).all()
    return render(request, "products.html", staff, rows=rows, q=q, cat=cat, page=page, categories=categories)


async def _form_ctx(session: AsyncSession) -> dict:
    return {
        "categories": (await session.scalars(select(Category).order_by(Category.sort, Category.name))).all(),
        "brands": (await session.scalars(select(Brand).order_by(Brand.name))).all(),
    }


@router.get("/products/new")
async def product_new(
    request: Request, staff: Staff = Depends(require("products.edit")), session: AsyncSession = Depends(get_session)
):
    return render(request, "product.html", staff, product=None, **await _form_ctx(session))


def _apply_product(product: Product, data: dict) -> None:
    name = s(data, "name")
    if not name:
        raise FormError("Вкажіть назву товару")
    product.name = name
    product.description = s(data, "description")
    product.image = s(data, "image") or None
    product.is_active = data.get("is_active") == "1"


@router.post("/products/new")
async def product_create(
    request: Request, staff: Staff = Depends(require("products.edit")), session: AsyncSession = Depends(get_session)
):
    data = await form_data(request)
    try:
        product = Product(name="", slug="", description="", is_active=True)
        _apply_product(product, data)
        category = await _category(session, data)
        brand = await _brand(session, s(data, "brand"))
        product.slug = await _unique_slug(session, Product, product.name)
        product.category_id, product.brand_id = category.id, brand.id if brand else None
        session.add(product)
        await session.flush()
    except FormError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back("/crm/products/new")
    _audit(session, staff, "product.created", "product", product.id, {"name": product.name})
    pid = product.id
    await session.commit()
    flash(request, "Товар створено. Додайте варіанти (артикули) нижче.", "ok")
    return back(f"/crm/products/{pid}")


async def _product(session: AsyncSession, product_id: int) -> Product:
    product = await session.get(Product, product_id, populate_existing=True)
    if product is None:
        raise HTTPException(status_code=404, detail="Товар не знайдено")
    return product


@router.get("/products/{product_id}")
async def product_edit(
    product_id: int,
    request: Request,
    staff: Staff = Depends(require("products.view")),
    session: AsyncSession = Depends(get_session),
):
    product = await _product(session, product_id)
    return render(request, "product.html", staff, product=product, **await _form_ctx(session))


@router.post("/products/{product_id}")
async def product_update(
    product_id: int,
    request: Request,
    staff: Staff = Depends(require("products.edit")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    product = await _product(session, product_id)
    url = f"/crm/products/{product_id}"
    try:
        _apply_product(product, data)
        product.category = await _category(session, data)
        product.brand = await _brand(session, s(data, "brand"))
    except FormError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back(url)
    _audit(session, staff, "product.updated", "product", product_id, {"name": product.name})
    await session.commit()
    flash(request, "Збережено", "ok")
    return back(url)


def _apply_variant(variant: Variant, data: dict) -> dict:
    """Заполняет вариант из формы; возвращает изменения цены для журнала."""
    sku = s(data, "sku")
    if not SKU_RE.match(sku):
        raise FormError("Артикул: 2–64 символи, латиниця, цифри, . _ - /")
    price = to_decimal(data.get("price"))
    if price is None or price < 0:
        raise FormError("Вкажіть ціну")
    wprice = to_decimal(data.get("price_wholesale")) if s(data, "price_wholesale") else None
    if wprice is not None and wprice < 0:
        raise FormError("Оптова ціна не може бути від'ємною")
    hexv = s(data, "color_hex")
    if hexv and not HEX_RE.match(hexv):
        raise FormError("Колір HEX у форматі #a1b2c3")
    diameter = to_decimal(data.get("diameter_mm")) if s(data, "diameter_mm") else None
    weight = to_int(data.get("weight_g")) if s(data, "weight_g") else None
    if (diameter is not None and not Decimal("0") < diameter < Decimal("10")) or (weight is not None and weight <= 0):
        raise FormError("Перевірте діаметр і вагу")
    changes = {}
    if variant.price is not None and money(price) != variant.price:
        changes["price"] = [str(variant.price), str(money(price))]
    variant.sku = sku
    variant.color_name = s(data, "color_name")
    variant.color_hex = hexv or None
    variant.diameter_mm = diameter
    variant.weight_g = weight
    variant.price = money(price)
    variant.price_wholesale = money(wprice) if wprice is not None else None
    variant.allow_preorder = data.get("allow_preorder") == "1"
    variant.is_active = data.get("is_active") == "1"
    variant.image = s(data, "image") or None
    return changes


async def _sku_taken(session: AsyncSession, sku: str, exclude_id: int | None = None) -> bool:
    stmt = select(Variant.id).where(Variant.sku == sku)
    if exclude_id:
        stmt = stmt.where(Variant.id != exclude_id)
    return bool(await session.scalar(stmt))


@router.post("/products/{product_id}/variants")
async def variant_create(
    product_id: int,
    request: Request,
    staff: Staff = Depends(require("products.edit")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    await _product(session, product_id)
    url = f"/crm/products/{product_id}"
    variant = Variant(product_id=product_id)
    try:
        _apply_variant(variant, data)
        if await _sku_taken(session, variant.sku):
            raise FormError(f"Артикул {variant.sku} уже існує")
    except FormError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back(url)
    session.add(variant)
    await session.flush()
    session.add(Stock(variant_id=variant.id, on_hand=0, reserved=0))
    _audit(session, staff, "variant.created", "variant", variant.id, {"sku": variant.sku, "price": str(variant.price)})
    await session.commit()
    flash(request, f"Варіант {variant.sku} додано. Залишок вносьте через «Прихід».", "ok")
    return back(url)


@router.post("/variants/{variant_id}")
async def variant_update(
    variant_id: int,
    request: Request,
    staff: Staff = Depends(require("products.edit")),
    session: AsyncSession = Depends(get_session),
):
    data = await form_data(request)
    variant = await session.get(Variant, variant_id)
    if variant is None:
        raise HTTPException(status_code=404, detail="Варіант не знайдено")
    url = f"/crm/products/{variant.product_id}"
    try:
        changes = _apply_variant(variant, data)
        if await _sku_taken(session, variant.sku, variant.id):
            raise FormError(f"Артикул {variant.sku} уже існує")
    except FormError as e:
        await session.rollback()
        flash(request, str(e), "error")
        return back(url)
    _audit(session, staff, "variant.updated", "variant", variant.id, {"sku": variant.sku, **changes})
    await session.commit()
    flash(request, f"Варіант {variant.sku} збережено", "ok")
    return back(url)
