"""Общее для страниц CRM: текущий сотрудник, права, рендер, формы, экспорт."""

from __future__ import annotations

import csv
import io
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from openpyxl import Workbook
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import Staff
from app.services.finance import TZ
from app.services.security import check_csrf, csrf_token
from app.services.staff import can
from app.services.workflow import Actor, WorkflowError
from app.web import flash, templates

SESSION_KEY = "crm"
IDLE_TIMEOUT_S = 12 * 60 * 60
PER_PAGE = 50


def _login_redirect(request: Request) -> HTTPException:
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return HTTPException(status_code=303, headers={"Location": f"/crm/login?next={quote(target)}"})


async def current_staff(request: Request, session: AsyncSession = Depends(get_session)) -> Staff:
    data = request.session.get(SESSION_KEY)
    staff = None
    if isinstance(data, dict) and time.time() - float(data.get("ts", 0)) < IDLE_TIMEOUT_S:
        staff = await session.get(Staff, data.get("id"))
        if staff is None or not staff.is_active or staff.session_version != data.get("v"):
            staff = None
    if staff is None:
        request.session.pop(SESSION_KEY, None)
        raise _login_redirect(request)
    assert isinstance(data, dict)
    data["ts"] = int(time.time())
    request.session[SESSION_KEY] = data
    request.state.staff = staff
    return staff


def require(perm: str) -> Callable[..., Awaitable[Staff]]:
    async def dep(staff: Staff = Depends(current_staff)) -> Staff:
        if not can(staff.role, perm):
            raise HTTPException(status_code=403, detail="Недостатньо прав для цієї дії")
        return staff

    return dep


def actor_of(staff: Staff) -> Actor:
    return Actor("user", staff.id, "crm")


def safe_next(target: str | None, default: str = "/crm") -> str:
    if target and target.startswith("/crm") and not target.startswith("//") and "\\" not in target:
        return target
    return default


def render(request: Request, name: str, staff: Staff | None, status_code: int = 200, **ctx: Any) -> Response:
    ctx.update(
        request=request,
        staff=staff,
        settings=get_settings(),
        can=(lambda perm: can(staff.role, perm)) if staff else (lambda perm: False),
        csrf=csrf_token(request),
        flashes=request.session.pop("flash", []),
        today=datetime.now(TZ).date(),
    )
    return templates.TemplateResponse(request, f"crm/{name}", ctx, status_code=status_code)


def back(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


async def form_data(request: Request) -> dict[str, Any]:
    """Читает форму и проверяет CSRF."""
    form = await request.form()
    check_csrf(request, form.get("csrf_token"))
    return {k: form.getlist(k) if len(form.getlist(k)) > 1 else form.get(k) for k in form.keys()}


async def act(request: Request, url: str, action: Awaitable[Any], ok: str) -> RedirectResponse:
    """Выполнить действие сервиса; ошибка бизнес-правила → сообщение на странице."""
    try:
        await action
    except WorkflowError as e:
        flash(request, str(e), "error")
    else:
        flash(request, ok, "ok")
    return back(url)


# ---------------------------------------------------------------- разбор полей


def s(data: dict, key: str) -> str:
    v = data.get(key)
    return v.strip() if isinstance(v, str) else ""


def to_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def to_decimal(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value).strip().replace(",", ".").replace(" ", ""))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def to_date(value: Any, default: date | None = None) -> date | None:
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return default


def qty_fields(data: dict, prefix: str) -> dict[int, int]:
    """Поля вида qty_<id>=<n> → {id: n} (пустые и нули пропускаются)."""
    out: dict[int, int] = {}
    for key, value in data.items():
        if not key.startswith(prefix):
            continue
        item_id = to_int(key[len(prefix) :])
        qty = to_int(value, 0)
        if item_id is not None and qty:
            out[item_id] = qty
    return out


class Page:
    def __init__(self, request: Request, total: int, per_page: int = PER_PAGE):
        self.number = max(to_int(request.query_params.get("page"), 1) or 1, 1)
        self.per_page = per_page
        self.total = total
        self.pages = max((total + per_page - 1) // per_page, 1)
        self.offset = (self.number - 1) * per_page
        params = {k: v for k, v in request.query_params.items() if k != "page"}
        self._base = "&".join(f"{quote(k)}={quote(v)}" for k, v in params.items())

    def url(self, n: int) -> str:
        return f"?{self._base}&page={n}" if self._base else f"?page={n}"


# ------------------------------------------------------------------- экспорт

Cell = str | int | float | Decimal | date | datetime | bool | None


def _cell(v: Cell) -> Cell:
    if isinstance(v, datetime):
        return v.astimezone(TZ).replace(tzinfo=None)
    return v


def export(fmt: str, filename: str, headers: Sequence[str], rows: Sequence[Sequence[Cell]]) -> Response:
    """CSV (UTF-8 с BOM, «;» — открывается в Excel) или XLSX."""
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(headers)
        for row in rows:
            w.writerow(["" if v is None else _cell(v) for v in row])
        body = ("﻿" + buf.getvalue()).encode()
        media = "text/csv; charset=utf-8"
        ext = "csv"
    else:
        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.append(list(headers))
        for row in rows:
            ws.append([float(v) if isinstance(v, Decimal) else _cell(v) for v in row])
        for col in ws.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 8), 60)
        out = io.BytesIO()
        wb.save(out)
        body = out.getvalue()
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M")
    return Response(
        body,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}-{stamp}.{ext}"'},
    )
