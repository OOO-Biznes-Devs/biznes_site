"""JSON-API для автодополнения Новой Почты на странице оформления."""

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.services import novaposhta as np

router = APIRouter(prefix="/api/np")

KIND_LABEL = {"branch": "Відділення", "postomat": "Поштомат", "cargo": "Вантажне відділення"}


@router.get("/cities")
async def cities(q: str = "", session: AsyncSession = Depends(get_session)):
    try:
        items = await np.search_cities(session, q)
    except np.NovaPoshtaError as exc:
        return JSONResponse({"error": str(exc), "items": []}, status_code=503)
    return {"items": [{"ref": c.ref, "name": c.label} for c in items]}


@router.get("/warehouses")
async def warehouses(city_ref: str = "", q: str = "", session: AsyncSession = Depends(get_session)):
    if not np.is_ref(city_ref):
        return JSONResponse({"error": "Оберіть місто", "items": []}, status_code=400)
    try:
        items = np.filter_warehouses(await np.city_warehouses(session, city_ref), q[:60])
    except np.NovaPoshtaError as exc:
        return JSONResponse({"error": str(exc), "items": []}, status_code=503)
    return {"items": [w.as_dict() | {"kind_label": KIND_LABEL[w.kind]} for w in items]}
