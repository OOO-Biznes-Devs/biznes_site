"""Запросы витрины: категории, фильтры, карточки товаров, поиск."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Brand, Category, Product, Stock, Variant
from app.services.availability import IN_STOCK, OUT, PREORDER, Availability, availability


@dataclass
class Filters:
    brands: list[str] = field(default_factory=list)  # slug
    colors: list[str] = field(default_factory=list)
    diameters: list[Decimal] = field(default_factory=list)
    weights: list[int] = field(default_factory=list)
    in_stock: bool = False
    sort: str = "popular"  # popular / price_asc / price_desc / name

    @classmethod
    def from_query(cls, params) -> Filters:
        def decimals(values):
            out = []
            for v in values:
                try:
                    out.append(Decimal(v))
                except InvalidOperation:
                    pass
            return out

        sort = params.get("sort", "popular")
        return cls(
            brands=[b for b in params.getlist("brand") if b][:20],
            colors=[c for c in params.getlist("color") if c][:30],
            diameters=decimals(params.getlist("diameter"))[:5],
            weights=[int(w) for w in params.getlist("weight") if w.isdigit()][:10],
            in_stock=params.get("in_stock") == "1",
            sort=sort if sort in {"popular", "price_asc", "price_desc", "name"} else "popular",
        )

    @property
    def active(self) -> bool:
        return bool(self.brands or self.colors or self.diameters or self.weights or self.in_stock)


@dataclass
class ProductCard:
    product: Product
    variants: list[Variant]  # подходящие под фильтр, активные

    @property
    def min_price(self) -> Decimal:
        return min(v.price for v in self.variants)

    @property
    def max_price(self) -> Decimal:
        return max(v.price for v in self.variants)

    @property
    def availability(self) -> Availability:
        """Лучший статус среди вариантов."""
        avs = [availability(v) for v in self.variants]
        for status in (IN_STOCK, PREORDER):
            matched = [a for a in avs if a.status == status]
            if matched:
                return Availability(status, sum(a.available for a in matched))
        return Availability(OUT, 0)

    @property
    def colors(self) -> list[tuple[str, str | None]]:
        seen: dict[str, str | None] = {}
        for v in self.variants:
            if v.color_name and v.color_name not in seen:
                seen[v.color_name] = v.color_hex
        return list(seen.items())

    @property
    def image(self) -> str | None:
        return self.product.image or next((v.image for v in self.variants if v.image), None)


async def categories(session: AsyncSession) -> list[Category]:
    return list(
        (await session.scalars(select(Category).where(Category.is_active).order_by(Category.sort, Category.name))).all()
    )


async def category_by_slug(session: AsyncSession, slug: str) -> Category | None:
    return await session.scalar(select(Category).where(Category.slug == slug, Category.is_active))


def _variant_conditions(f: Filters) -> list:
    conds = [Variant.is_active]
    if f.colors:
        conds.append(Variant.color_name.in_(f.colors))
    if f.diameters:
        conds.append(Variant.diameter_mm.in_(f.diameters))
    if f.weights:
        conds.append(Variant.weight_g.in_(f.weights))
    if f.in_stock:
        conds.append(
            or_(
                Variant.allow_preorder,
                select(Stock.variant_id).where(Stock.variant_id == Variant.id, Stock.on_hand > Stock.reserved).exists(),
            )
        )
    return conds


def _base_products(category_id: int | None) -> Select:
    stmt = select(Product).where(Product.is_active)
    if category_id is not None:
        stmt = stmt.where(Product.category_id == category_id)
    return stmt


async def product_cards(
    session: AsyncSession, *, category_id: int | None = None, f: Filters | None = None, search: str = ""
) -> list[ProductCard]:
    f = f or Filters()
    stmt = _base_products(category_id)
    if f.brands:
        stmt = stmt.join(Brand, Product.brand_id == Brand.id).where(Brand.slug.in_(f.brands))
    if search:
        pattern = f"%{search}%"
        stmt = stmt.outerjoin(Brand, Product.brand_id == Brand.id) if not f.brands else stmt
        stmt = stmt.where(
            or_(
                Product.name.ilike(pattern),
                Brand.name.ilike(pattern),
                select(Variant.id)
                .where(
                    Variant.product_id == Product.id,
                    or_(Variant.color_name.ilike(pattern), Variant.sku.ilike(pattern)),
                )
                .exists(),
            )
        )
    conds = _variant_conditions(f)
    stmt = stmt.where(select(Variant.id).where(Variant.product_id == Product.id, *conds).exists())
    products = (await session.scalars(stmt.order_by(Product.id))).unique().all()

    cards = []
    for p in products:
        variants = [v for v in p.variants if _matches(v, f)]
        if variants:
            cards.append(ProductCard(p, variants))

    if f.sort == "price_asc":
        cards.sort(key=lambda c: c.min_price)
    elif f.sort == "price_desc":
        cards.sort(key=lambda c: c.min_price, reverse=True)
    elif f.sort == "name":
        cards.sort(key=lambda c: c.product.name.lower())
    else:  # сначала то, что есть в наличии
        order = {IN_STOCK: 0, PREORDER: 1, OUT: 2}
        cards.sort(key=lambda c: (order[c.availability.status], c.product.id))
    return cards


def _matches(v: Variant, f: Filters) -> bool:
    if not v.is_active:
        return False
    if f.colors and v.color_name not in f.colors:
        return False
    if f.diameters and v.diameter_mm not in f.diameters:
        return False
    if f.weights and v.weight_g not in f.weights:
        return False
    if f.in_stock and availability(v).status == OUT:
        return False
    return True


@dataclass
class FacetOptions:
    brands: list[tuple[str, str]]  # slug, name
    colors: list[tuple[str, str | None]]
    diameters: list[Decimal]
    weights: list[int]


async def facets(session: AsyncSession, category_id: int) -> FacetOptions:
    base = (
        select(Variant)
        .join(Product, Variant.product_id == Product.id)
        .where(Product.category_id == category_id, Product.is_active, Variant.is_active)
    )
    sub = base.subquery()
    brands = (
        await session.execute(
            select(Brand.slug, Brand.name)
            .join(Product, Product.brand_id == Brand.id)
            .where(
                Product.category_id == category_id,
                Product.is_active,
                select(Variant.id).where(Variant.product_id == Product.id, Variant.is_active).exists(),
            )
            .distinct()
            .order_by(Brand.name)
        )
    ).all()
    colors = (
        await session.execute(
            select(sub.c.color_name, func.max(sub.c.color_hex))
            .where(sub.c.color_name != "")
            .group_by(sub.c.color_name)
            .order_by(sub.c.color_name)
        )
    ).all()
    diameters = (
        await session.scalars(
            select(sub.c.diameter_mm).where(sub.c.diameter_mm.is_not(None)).distinct().order_by(sub.c.diameter_mm)
        )
    ).all()
    weights = (
        await session.scalars(
            select(sub.c.weight_g).where(sub.c.weight_g.is_not(None)).distinct().order_by(sub.c.weight_g)
        )
    ).all()
    return FacetOptions(
        brands=[(r[0], r[1]) for r in brands],
        colors=[(r[0], r[1]) for r in colors],
        diameters=list(diameters),
        weights=list(weights),
    )


async def product_by_slug(session: AsyncSession, slug: str) -> Product | None:
    return await session.scalar(select(Product).where(Product.slug == slug, Product.is_active))


@dataclass
class OptionChoice:
    label: str
    sku: str
    selected: bool
    hex: str | None = None
    available: bool = True


def option_groups(variants: list[Variant], selected: Variant) -> dict[str, list[OptionChoice]]:
    """Чипы выбора варианта: цвет, диаметр, вес.

    Каждый чип ведёт на вариант, который совпадает с текущим по остальным
    параметрам, а если такого нет — на первый вариант с этим значением.
    """
    dims = {
        "Колір": lambda v: v.color_name or None,
        "Діаметр": lambda v: v.diameter_mm,
        "Вага котушки": lambda v: v.weight_g,
    }
    labels = {
        "Колір": lambda v: v.color_name,
        "Діаметр": lambda v: f"{v.diameter_mm.normalize():f} мм",
        "Вага котушки": lambda v: f"{v.weight_g / 1000:g} кг" if v.weight_g >= 1000 else f"{v.weight_g} г",
    }
    groups: dict[str, list[OptionChoice]] = {}
    for name, key in dims.items():
        values = []
        for v in variants:
            k = key(v)
            if k is not None and k not in values:
                values.append(k)
        if len(values) < 2 and not (name == "Колір" and values):
            continue
        others = [d for d in dims if d != name]
        choices = []
        for value in values:
            candidates = [v for v in variants if key(v) == value]
            best = next(
                (c for c in candidates if all(dims[o](c) == dims[o](selected) for o in others)),
                candidates[0],
            )
            choices.append(
                OptionChoice(
                    label=labels[name](best),
                    sku=best.sku,
                    selected=key(selected) == value,
                    hex=best.color_hex if name == "Колір" else None,
                    available=availability(best).can_buy,
                )
            )
        groups[name] = choices
    return groups


async def sitemap_entries(session: AsyncSession) -> tuple[list[Category], list[Product]]:
    cats = await categories(session)
    prods = (
        (
            await session.scalars(
                select(Product)
                .join(Category, Product.category_id == Category.id)
                .where(
                    and_(Product.is_active, Category.is_active),
                    select(Variant.id).where(Variant.product_id == Product.id, Variant.is_active).exists(),
                )
                .order_by(Product.id)
            )
        )
        .unique()
        .all()
    )
    return cats, list(prods)
