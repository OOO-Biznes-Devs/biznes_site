"""Импорт каталога и остатков из Excel.

Лист «Каталог» (или первый лист), первая строка — заголовки (см. COLUMNS).
Ключ строки — sku: существующие варианты обновляются, новые создаются.
Товары, которых нет в файле, не трогаются.
Колонка qty — фактический остаток; разница проводится движением `import`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Brand, Category, ImportBatch, Product, Stock, StockMovement, Variant
from app.services.audit import audit
from app.services.utils import money, slugify

COLUMNS = [
    "sku",
    "category",
    "brand",
    "product",
    "color",
    "color_hex",
    "diameter_mm",
    "weight_g",
    "price",
    "price_wholesale",
    "qty",
    "allow_preorder",
    "active",
    "description",
    "image",
]
REQUIRED = ["sku", "category", "product", "price"]
EXAMPLE_ROWS = [
    [
        "PETG-SUN-175-1K-GRY",
        "PETG",
        "Sunlu",
        "PETG Sunlu",
        "Grey",
        "#8a8d91",
        1.75,
        1000,
        646,
        590,
        1,
        0,
        1,
        "PETG 1.75 мм, котушка 1 кг",
        "",
    ],
    ["PETG-SUN-175-1K-BLK", "PETG", "Sunlu", "PETG Sunlu", "Black", "#111111", 1.75, 1000, 646, 590, 12, 0, 1, "", ""],
    [
        "PLA-333-175-1K-WHT",
        "PLA",
        "333 Print",
        "PLA 333 Print",
        "White",
        "#f5f5f5",
        1.75,
        1000,
        520,
        480,
        0,
        1,
        1,
        "",
        "",
    ],
    ["TPU-SUN-175-1K-RED", "TPU", "Sunlu", "TPU 95A Sunlu", "Red", "#c62828", 1.75, 1000, 890, "", 3, 0, 1, "", ""],
    ["ACC-NOZZLE-04", "Аксесуари", "", "Сопло латунне 0.4 мм", "", "", "", "", 60, 45, 50, 0, 1, "", ""],
]
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


@dataclass
class ImportResult:
    rows_total: int = 0
    created: int = 0
    updated: int = 0
    stock_changes: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def rows_ok(self) -> int:
        return self.created + self.updated


def make_template(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Каталог"
    ws.append(COLUMNS)
    for row in EXAMPLE_ROWS:
        ws.append(row)
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = max(12, len(str(col[0].value)) + 4)
    wb.save(path)


def _str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _dec(v, name: str) -> Decimal | None:
    s = _str(v).replace(",", ".").replace(" ", "")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"{name}: «{v}» не число") from exc
    if d < 0:
        raise ValueError(f"{name}: від'ємне значення")
    return d


def _int(v, name: str) -> int | None:
    d = _dec(v, name)
    if d is None:
        return None
    if d != d.to_integral_value():
        raise ValueError(f"{name}: має бути ціле число")
    return int(d)


def _bool(v, default: bool) -> bool:
    s = _str(v).lower()
    if not s:
        return default
    return s in {"1", "так", "да", "yes", "y", "true", "+"}


def read_rows(path: Path) -> list[dict]:
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb["Каталог"] if "Каталог" in wb.sheetnames else wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    header = [_str(h).lower() for h in next(rows, [])]
    missing = [c for c in REQUIRED if c not in header]
    if missing:
        raise ValueError(f"У файлі немає колонок: {', '.join(missing)}")
    out = []
    for i, row in enumerate(rows, start=2):
        if row is None or all(_str(c) == "" for c in row):
            continue
        item = {h: row[idx] if idx < len(row) else None for idx, h in enumerate(header) if h}
        item["_row"] = i
        out.append(item)
    wb.close()
    return out


async def import_catalog(
    session: AsyncSession,
    path: Path,
    *,
    dry_run: bool = False,
    source: str = "cli",
    staff_id: int | None = None,
    file_name: str | None = None,
) -> ImportResult:
    """Импорт в одной транзакции. При dry_run всё откатывается.

    staff_id — сотрудник CRM (для журнала); file_name — исходное имя загруженного файла.
    """
    result = ImportResult(dry_run=dry_run)
    name = file_name or path.name
    rows = read_rows(path)
    result.rows_total = len(rows)

    categories = {c.name.lower(): c for c in (await session.scalars(select(Category))).all()}
    brands = {b.name.lower(): b for b in (await session.scalars(select(Brand))).all()}
    products: dict[tuple[str, str], Product] = {}
    for p in (await session.scalars(select(Product))).unique().all():
        products[(p.brand.name.lower() if p.brand else "", p.name.lower())] = p
    used_slugs = set((await session.scalars(select(Product.slug))).all())
    seen_skus: set[str] = set()

    for row in rows:
        n = row["_row"]
        try:
            sku = _str(row.get("sku"))
            if not sku:
                raise ValueError("порожній sku")
            if sku in seen_skus:
                raise ValueError(f"sku {sku} повторюється у файлі")
            seen_skus.add(sku)
            cat_name, prod_name = _str(row.get("category")), _str(row.get("product"))
            if not cat_name or not prod_name:
                raise ValueError("порожні category або product")
            price = _dec(row.get("price"), "price")
            if price is None:
                raise ValueError("порожня price")
            wprice = _dec(row.get("price_wholesale"), "price_wholesale")
            qty = _int(row.get("qty"), "qty")
            diameter = _dec(row.get("diameter_mm"), "diameter_mm")
            weight = _int(row.get("weight_g"), "weight_g")
            hex_ = _str(row.get("color_hex")) or None
            if hex_ and not HEX_RE.match(hex_):
                raise ValueError(f"color_hex «{hex_}» має бути у форматі #RRGGBB")

            async with session.begin_nested():
                category = categories.get(cat_name.lower())
                if category is None:
                    category = Category(name=cat_name, slug=slugify(cat_name), description="", sort=100, is_active=True)
                    session.add(category)
                    categories[cat_name.lower()] = category
                brand_name = _str(row.get("brand"))
                brand = None
                if brand_name:
                    brand = brands.get(brand_name.lower())
                    if brand is None:
                        brand = Brand(name=brand_name, slug=slugify(brand_name))
                        session.add(brand)
                        brands[brand_name.lower()] = brand
                key = (brand_name.lower(), prod_name.lower())
                product = products.get(key)
                if product is None:
                    slug = base = slugify(
                        f"{brand_name} {prod_name}"
                        if brand_name and brand_name.lower() not in prod_name.lower()
                        else prod_name
                    )
                    i = 2
                    while slug in used_slugs:
                        slug, i = f"{base}-{i}", i + 1
                    used_slugs.add(slug)
                    product = Product(
                        name=prod_name, slug=slug, category=category, brand=brand, description="", is_active=True
                    )
                    session.add(product)
                    products[key] = product
                else:
                    product.category = category
                description = _str(row.get("description"))
                if description:
                    product.description = description

                variant = await session.scalar(select(Variant).where(Variant.sku == sku))
                is_new = variant is None
                if is_new:
                    variant = Variant(sku=sku, product=product)
                    session.add(variant)
                else:
                    variant.product = product
                variant.color_name = _str(row.get("color"))
                variant.color_hex = hex_
                variant.diameter_mm = diameter
                variant.weight_g = weight
                variant.price = money(price)
                variant.price_wholesale = money(wprice) if wprice is not None else None
                variant.allow_preorder = _bool(row.get("allow_preorder"), False)
                variant.is_active = _bool(row.get("active"), True)
                variant.image = _str(row.get("image")) or None
                await session.flush()

                if qty is not None:
                    stock = await session.get(Stock, variant.id, with_for_update=True)
                    if stock is None:
                        stock = Stock(variant_id=variant.id, on_hand=0, reserved=0)
                        session.add(stock)
                        await session.flush()
                    if qty < stock.reserved:
                        raise ValueError(f"qty {qty} менше за резерв {stock.reserved}")
                    diff = qty - stock.on_hand
                    if diff:
                        stock.on_hand = qty
                        session.add(
                            StockMovement(
                                variant_id=variant.id,
                                type="import",
                                qty=diff,
                                on_hand_after=qty,
                                reason=f"Імпорт {name}",
                                source=source,
                                staff_id=staff_id,
                            )
                        )
                        result.stock_changes += 1
                elif is_new:
                    session.add(Stock(variant_id=variant.id, on_hand=0, reserved=0))
                await session.flush()
            if is_new:
                result.created += 1
            else:
                result.updated += 1
        except ValueError as exc:
            result.errors.append(f"Рядок {n}: {exc}")

    if dry_run:
        await session.rollback()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    session.add(
        ImportBatch(
            file_name=name,
            file_sha256=digest,
            dry_run=dry_run,
            rows_total=result.rows_total,
            rows_ok=result.rows_ok,
            errors=result.errors,
        )
    )
    audit(
        session,
        action="catalog.import",
        entity="import",
        actor_type="user" if staff_id else "system",
        actor_id=staff_id,
        source=source,
        data={
            "file": name,
            "dry_run": dry_run,
            "created": result.created,
            "updated": result.updated,
            "stock_changes": result.stock_changes,
            "errors": len(result.errors),
        },
    )
    await session.commit()
    return result
