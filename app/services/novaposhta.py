"""Справочники Новой Почты для оформления заказа.

Браузер обращается только к нашему API (/api/np/*), ключ НП на фронт не попадает.

- Города ищутся через `Address.getCities` (FindByString), ответ кэшируется в `np_cache`.
- Отделения и поштомати города загружаются одним запросом `Address.getWarehouses`
  (CityRef), сокращаются до нужных полей и кэшируются. Автодополнение и проверка
  выбранного отделения при оформлении работают по этому кэшу.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import NpCache

log = logging.getLogger("novaposhta")

REF_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
POSTOMAT_CATEGORY = "Postomat"


class NovaPoshtaError(Exception):
    """НП недоступна или вернула ошибку."""


@dataclass(frozen=True)
class City:
    ref: str
    name: str
    area: str

    @property
    def label(self) -> str:
        return f"{self.name} ({self.area} обл.)" if self.area else self.name


@dataclass(frozen=True)
class Warehouse:
    ref: str
    number: str
    name: str
    kind: str  # branch / postomat / cargo

    def as_dict(self) -> dict:
        return {"ref": self.ref, "number": self.number, "name": self.name, "kind": self.kind}


def is_ref(value: str) -> bool:
    return bool(REF_RE.match(value or ""))


async def _call(model: str, method: str, props: dict) -> list[dict]:
    s = get_settings()
    if not s.np_api_key:
        raise NovaPoshtaError("NP_API_KEY не задано")
    payload = {"apiKey": s.np_api_key, "modelName": model, "calledMethod": method, "methodProperties": props}
    try:
        async with httpx.AsyncClient(timeout=s.np_timeout_s) as client:
            resp = await client.post(s.np_api_url, json=payload)
            resp.raise_for_status()
            body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("NP %s.%s failed: %s", model, method, exc.__class__.__name__)
        raise NovaPoshtaError("Нова Пошта тимчасово недоступна") from exc
    if not body.get("success"):
        log.warning("NP %s.%s errors: %s", model, method, body.get("errors"))
        raise NovaPoshtaError("; ".join(body.get("errors") or ["Помилка Нової Пошти"]))
    return body.get("data") or []


def _cache_key(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


async def _cached(session: AsyncSession, key: str) -> list | None:
    row = await session.get(NpCache, key)
    if row and row.expires_at > datetime.now(UTC):
        return row.data
    return None


async def _store(session: AsyncSession, key: str, data: list, hours: int) -> None:
    expires = datetime.now(UTC) + timedelta(hours=hours)
    await session.execute(
        pg_insert(NpCache)
        .values(key=key, data=data, expires_at=expires)
        .on_conflict_do_update(index_elements=[NpCache.key], set_={"data": data, "expires_at": expires})
    )
    await session.execute(delete(NpCache).where(NpCache.expires_at < datetime.now(UTC) - timedelta(days=1)))
    await session.commit()


async def search_cities(session: AsyncSession, query: str, limit: int = 20) -> list[City]:
    query = " ".join(query.split())[:50]
    if len(query) < 2:
        return []
    key = _cache_key("cities", query.lower(), limit)
    data = await _cached(session, key)
    if data is None:
        raw = await _call("Address", "getCities", {"FindByString": query, "Limit": str(limit), "Page": "1"})
        data = [
            {
                "ref": c.get("Ref", ""),
                "name": c.get("Description", ""),
                "area": c.get("AreaDescription", ""),
            }
            for c in raw
        ]
        await _store(session, key, data, get_settings().np_cache_cities_hours)
    return [City(**c) for c in data]


async def get_city(session: AsyncSession, ref: str) -> City | None:
    if not is_ref(ref):
        return None
    key = _cache_key("city", ref)
    data = await _cached(session, key)
    if data is None:
        raw = await _call("Address", "getCities", {"Ref": ref})
        data = [
            {"ref": c.get("Ref", ""), "name": c.get("Description", ""), "area": c.get("AreaDescription", "")}
            for c in raw
        ]
        await _store(session, key, data, get_settings().np_cache_cities_hours)
    return City(**data[0]) if data else None


def _warehouse_kind(raw: dict) -> str:
    if raw.get("CategoryOfWarehouse") == POSTOMAT_CATEGORY:
        return "postomat"
    if raw.get("CategoryOfWarehouse") == "Store":
        return "cargo"
    return "branch"


async def city_warehouses(session: AsyncSession, city_ref: str) -> list[Warehouse]:
    if not is_ref(city_ref):
        return []
    key = _cache_key("warehouses", city_ref)
    data = await _cached(session, key)
    if data is None:
        raw = await _call("Address", "getWarehouses", {"CityRef": city_ref})
        data = [
            {
                "ref": w.get("Ref", ""),
                "number": str(w.get("Number", "")),
                "name": w.get("Description", ""),
                "kind": _warehouse_kind(w),
            }
            for w in raw
            if w.get("WarehouseStatus", "Working") == "Working"
        ]
        data.sort(key=lambda w: (int(w["number"]) if w["number"].isdigit() else 10**9, w["name"]))
        await _store(session, key, data, get_settings().np_cache_warehouses_hours)
    return [Warehouse(**w) for w in data]


def filter_warehouses(items: list[Warehouse], query: str, limit: int = 50) -> list[Warehouse]:
    """«12» — отделение №12 первым; иначе подстрока в названии/адресе."""
    q = query.strip().lower().lstrip("№#")
    if not q:
        return items[:limit]
    if q.isdigit():
        exact = [w for w in items if w.number == q]
        rest = [w for w in items if w.number.startswith(q) and w.number != q]
        return (exact + rest)[:limit]
    words = q.split()
    return [w for w in items if all(word in w.name.lower() for word in words)][:limit]


async def find_warehouse(session: AsyncSession, city_ref: str, warehouse_ref: str) -> Warehouse | None:
    for w in await city_warehouses(session, city_ref):
        if w.ref == warehouse_ref:
            return w
    return None
