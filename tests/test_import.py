from openpyxl import Workbook
from sqlalchemy import func, select

from app.models import ImportBatch, Stock, StockMovement, Variant
from app.services.importer import COLUMNS, import_catalog, make_template


async def test_template_import_dry_run_then_apply(session, tmp_path):
    path = tmp_path / "catalog.xlsx"
    make_template(path)
    res = await import_catalog(session, path, dry_run=True)
    assert (res.created, res.errors) == (5, [])
    assert await session.scalar(select(func.count()).select_from(Variant)) == 0

    res = await import_catalog(session, path)
    assert (res.created, res.updated, res.stock_changes) == (5, 0, 4)
    grey = await session.scalar(select(Variant).where(Variant.sku == "PETG-SUN-175-1K-GRY"))
    black = await session.scalar(select(Variant).where(Variant.sku == "PETG-SUN-175-1K-BLK"))
    assert grey.product_id == black.product_id  # варианты одной карточки
    assert grey.product.brand.name == "Sunlu"
    assert (await session.get(Stock, black.id)).on_hand == 12

    res = await import_catalog(session, path)  # повтор — только обновления
    assert (res.created, res.updated, res.stock_changes) == (0, 5, 0)
    assert await session.scalar(select(func.count()).select_from(ImportBatch)) == 3


async def test_import_errors_and_reserve_guard(session, tmp_path):
    path = tmp_path / "c.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(COLUMNS)
    ws.append(["A-1", "PLA", "", "PLA Test", "Red", "#ff0000", 1.75, 1000, 500, "", 5, 0, 1, "", ""])
    ws.append(["", "PLA", "", "PLA Test", "", "", "", "", 1, "", 1, 0, 1, "", ""])
    ws.append(["A-2", "PLA", "", "PLA Test", "Blue", "blue", "", "", 500, "", 1, 0, 1, "", ""])
    ws.append(["A-3", "PLA", "", "PLA Test", "Green", "", "", "", "abc", "", 1, 0, 1, "", ""])
    wb.save(path)
    res = await import_catalog(session, path)
    assert res.created == 1 and len(res.errors) == 3

    v = await session.scalar(select(Variant).where(Variant.sku == "A-1"))
    st = await session.get(Stock, v.id)
    st.reserved = 4
    await session.commit()
    ws.cell(row=2, column=COLUMNS.index("qty") + 1, value=3)
    wb.save(path)
    res = await import_catalog(session, path)
    assert any("менше за резерв" in e for e in res.errors)
    await session.refresh(st)
    assert st.on_hand == 5
    moves = (await session.scalars(select(StockMovement.qty))).all()
    assert moves == [5]
