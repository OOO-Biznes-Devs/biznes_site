"""CRM: склад — остатки, движения, приход, списание, инвентаризация, импорт Excel."""

from __future__ import annotations

import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crm.deps import (
    Page,
    actor_of,
    back,
    export,
    form_data,
    render,
    require,
    s,
    to_date,
    to_int,
)
from app.db import get_session
from app.models import Category, Product, Staff, Stock, StockMovement, Variant
from app.services import stock as stock_svc
from app.services.finance import day_bounds
from app.services.importer import import_catalog, make_template
from app.services.security import check_csrf
from app.services.workflow import WorkflowError
from app.web import flash

router = APIRouter()

MOVEMENT_TYPES = {
    "import": "Імпорт",
    "receipt": "Прихід",
    "write_off": "Списання",
    "shipment": "Відвантаження",
    "return": "Повернення",
    "adjustment": "Інвентаризація",
}
MAX_UPLOAD = 5 * 1024 * 1024


def _variants_query(request: Request) -> tuple[Select, dict]:
    qp = request.query_params
    f = {
        "q": qp.get("q", "").strip(),
        "category": to_int(qp.get("category")),
        "only": qp.get("only", ""),
        "inactive": qp.get("inactive") == "1",
    }
    stmt = (
        select(Variant).join(Product, Product.id == Variant.product_id).outerjoin(Stock, Stock.variant_id == Variant.id)
    )
    if not f["inactive"]:
        stmt = stmt.where(Variant.is_active)
    if f["q"]:
        like = f"%{f['q']}%"
        stmt = stmt.where(or_(Variant.sku.ilike(like), Product.name.ilike(like), Variant.color_name.ilike(like)))
    if f["category"]:
        stmt = stmt.where(Product.category_id == f["category"])
    free = func.coalesce(Stock.on_hand, 0) - func.coalesce(Stock.reserved, 0)
    if f["only"] == "zero":
        stmt = stmt.where(free <= 0)
    elif f["only"] == "low":
        stmt = stmt.where(free <= 2)
    elif f["only"] == "reserved":
        stmt = stmt.where(Stock.reserved > 0)
    return stmt.order_by(Product.name, Variant.sku), f


@router.get("/stock")
async def stock_list(
    request: Request, staff: Staff = Depends(require("stock.view")), session: AsyncSession = Depends(get_session)
):
    stmt, f = _variants_query(request)
    fmt = request.query_params.get("export")
    if fmt in ("csv", "xlsx"):
        rows = (await session.scalars(stmt)).unique().all()
        return export(
            fmt,
            "stock",
            ["Артикул", "Товар", "Колір", "Параметри", "Ціна", "Залишок", "Резерв", "Вільно", "Активний"],
            [
                [v.sku, v.product.name, v.color_name, v.options_label, v.price,
                 v.stock.on_hand if v.stock else 0, v.stock.reserved if v.stock else 0,
                 v.stock.available if v.stock else 0, v.is_active]
                for v in rows
            ],
        )  # fmt: skip
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total, per_page=100)
    rows = (await session.scalars(stmt.offset(page.offset).limit(page.per_page))).unique().all()
    totals = (await session.execute(select(func.sum(Stock.on_hand), func.sum(Stock.reserved)))).one()
    categories = (await session.scalars(select(Category).order_by(Category.sort, Category.name))).all()
    return render(
        request, "stock.html", staff, rows=rows, f=f, page=page, categories=categories,
        total_on_hand=totals[0] or 0, total_reserved=totals[1] or 0,
    )  # fmt: skip


@router.get("/stock/movements")
async def movements(
    request: Request, staff: Staff = Depends(require("stock.view")), session: AsyncSession = Depends(get_session)
):
    qp = request.query_params
    f = {
        "type": qp.get("type", ""),
        "q": qp.get("q", "").strip(),
        "date_from": to_date(qp.get("date_from")),
        "date_to": to_date(qp.get("date_to")),
    }
    stmt = select(StockMovement, Variant).join(Variant, Variant.id == StockMovement.variant_id)
    if f["type"] in MOVEMENT_TYPES:
        stmt = stmt.where(StockMovement.type == f["type"])
    if f["q"]:
        stmt = stmt.where(or_(Variant.sku.ilike(f"%{f['q']}%"), StockMovement.reason.ilike(f"%{f['q']}%")))
    if f["date_from"] or f["date_to"]:
        start, end = day_bounds(f["date_from"] or f["date_to"], f["date_to"] or f["date_from"])
        stmt = stmt.where(StockMovement.created_at >= start, StockMovement.created_at < end)
    stmt = stmt.order_by(StockMovement.id.desc())
    staff_names = {st.id: st.name for st in (await session.scalars(select(Staff))).all()}
    fmt = qp.get("export")
    if fmt in ("csv", "xlsx"):
        rows = (await session.execute(stmt.limit(100000))).unique().all()
        return export(
            fmt,
            "movements",
            ["Час", "Тип", "Артикул", "Товар", "Кількість", "Залишок після", "Підстава", "Хто", "Джерело"],
            [
                [m.created_at, MOVEMENT_TYPES.get(m.type, m.type), v.sku, v.title, m.qty, m.on_hand_after,
                 m.reason, staff_names.get(m.staff_id or 0, ""), m.source]
                for m, v in rows
            ],
        )  # fmt: skip
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = Page(request, total, per_page=100)
    rows = (await session.execute(stmt.offset(page.offset).limit(page.per_page))).unique().all()
    return render(
        request, "movements.html", staff, rows=rows, f=f, page=page, types=MOVEMENT_TYPES, staff_names=staff_names
    )


# ------------------------------------------------------------------ приход


@router.get("/stock/receipt")
async def receipt_form(request: Request, staff: Staff = Depends(require("stock.edit"))):
    return render(request, "receipt.html", staff, rows=range(12))


async def _skus(session: AsyncSession, skus: set[str]) -> dict[str, int]:
    if not skus:
        return {}
    rows = await session.execute(select(Variant.sku, Variant.id).where(Variant.sku.in_(skus)))
    return {sku: vid for sku, vid in rows.all()}


@router.post("/stock/receipt")
async def receipt_post(
    request: Request, staff: Staff = Depends(require("stock.edit")), session: AsyncSession = Depends(get_session)
):
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    skus = [str(x).strip() for x in form.getlist("sku")]
    qtys = [to_int(x) for x in form.getlist("qty")]
    pairs = [(sku, q) for sku, q in zip(skus, qtys, strict=False) if sku]
    ids = await _skus(session, {sku for sku, _ in pairs})
    errors = [f"Артикул «{sku}» не знайдено" for sku, _ in pairs if sku not in ids]
    errors += [f"«{sku}»: вкажіть кількість більше нуля" for sku, q in pairs if not q or q <= 0]
    lines: dict[int, int] = {}
    for sku, q in pairs:
        if sku in ids and q and q > 0:
            lines[ids[sku]] = lines.get(ids[sku], 0) + q
    reason = str(form.get("reason") or "").strip() or "Прихід"
    if errors or not lines:
        for e in errors or ["Додайте хоча б одну позицію"]:
            flash(request, e, "error")
        return back("/crm/stock/receipt")
    try:
        res = await stock_svc.receipt(session, lines, reason, actor_of(staff))
    except WorkflowError as e:
        flash(request, str(e), "error")
        return back("/crm/stock/receipt")
    msg = f"Прихід проведено: {res.lines} поз., {res.units} шт."
    if res.allocated:
        msg += " Зарезервовано під замовлення: " + ", ".join(f"{n} ({q} шт)" for n, q in res.allocated.items())
    if res.subscribers:
        msg += f". Менеджеру передано {res.subscribers} запит(ів) «повідомити про появу»"
    flash(request, msg, "ok")
    return back("/crm/stock/movements?type=receipt")


@router.post("/stock/write-off")
async def write_off_post(
    request: Request, staff: Staff = Depends(require("stock.edit")), session: AsyncSession = Depends(get_session)
):
    data = await form_data(request)
    ids = await _skus(session, {s(data, "sku")})
    vid = ids.get(s(data, "sku"))
    url = s(data, "back") if s(data, "back").startswith("/crm/") else "/crm/stock"
    if vid is None:
        flash(request, "Артикул не знайдено", "error")
        return back(url)
    try:
        st = await stock_svc.write_off(session, vid, to_int(data.get("qty"), 0) or 0, s(data, "reason"),
                                       actor_of(staff))  # fmt: skip
    except WorkflowError as e:
        flash(request, str(e), "error")
    else:
        flash(request, f"Списано. Залишок: {st.on_hand} шт", "ok")
    return back(url)


# ----------------------------------------------------------- инвентаризация


@router.get("/stock/inventory")
async def inventory_form(
    request: Request, staff: Staff = Depends(require("stock.edit")), session: AsyncSession = Depends(get_session)
):
    stmt, f = _variants_query(request)
    rows = (await session.scalars(stmt.limit(500))).unique().all()
    categories = (await session.scalars(select(Category).order_by(Category.sort, Category.name))).all()
    return render(request, "inventory.html", staff, rows=rows, f=f, categories=categories)


@router.post("/stock/inventory")
async def inventory_post(
    request: Request, staff: Staff = Depends(require("stock.edit")), session: AsyncSession = Depends(get_session)
):
    data = await form_data(request)
    counts: dict[int, int] = {}
    for key, value in data.items():
        if key.startswith("fact_") and str(value).strip() != "":
            vid, qty = to_int(key[5:]), to_int(value)
            if vid is not None and qty is not None:
                counts[vid] = qty
    try:
        diffs = await stock_svc.inventory(session, counts, s(data, "note") or "Інвентаризація", actor_of(staff))
    except WorkflowError as e:
        flash(request, str(e), "error")
        return back("/crm/stock/inventory")
    flash(request, f"Перевірено позицій: {len(counts)}, розбіжностей: {len(diffs)}", "ok")
    return back("/crm/stock/movements?type=adjustment")


# ------------------------------------------------------------------- импорт


@router.get("/stock/import")
async def import_form(request: Request, staff: Staff = Depends(require("stock.edit"))):
    return render(request, "import.html", staff, result=None)


@router.get("/stock/import/template")
async def import_template(staff: Staff = Depends(require("stock.edit"))):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "catalog_template.xlsx"
        make_template(path)
        body = path.read_bytes()
    return Response(
        body,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="catalog_template.xlsx"'},
    )


@router.post("/stock/import")
async def import_post(
    request: Request, staff: Staff = Depends(require("stock.edit")), session: AsyncSession = Depends(get_session)
):
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    upload = form.get("file")
    dry_run = form.get("apply") != "1"
    if upload is None or isinstance(upload, str) or not upload.filename:
        flash(request, "Оберіть файл .xlsx", "error")
        return back("/crm/stock/import")
    name = Path(upload.filename).name
    body = await upload.read(MAX_UPLOAD + 1)
    if not name.lower().endswith(".xlsx") or len(body) > MAX_UPLOAD:
        flash(request, "Потрібен файл .xlsx до 5 МБ", "error")
        return back("/crm/stock/import")
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "upload.xlsx"
        path.write_bytes(body)
        try:
            result = await import_catalog(
                session, path, dry_run=dry_run, source="crm", staff_id=staff.id, file_name=name
            )
        except Exception:  # битый файл
            await session.rollback()
            flash(request, "Не вдалося прочитати файл. Перевірте, що це .xlsx за шаблоном", "error")
            return back("/crm/stock/import")
    return render(request, "import.html", staff, result=result, file_name=name)
