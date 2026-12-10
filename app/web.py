"""Шаблоны и общий контекст страниц."""

import hashlib
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.services import catalog
from app.services.cart import cart_count
from app.services.security import csrf_token
from app.services.utils import fmt_money, fmt_uah

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.filters["money"] = fmt_money
templates.env.filters["uah"] = fmt_uah

_KYIV = ZoneInfo("Europe/Kyiv")


def fmt_dt(value: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if value is None:
        return ""
    return value.astimezone(_KYIV).strftime(fmt)


def fmt_date(value: date | datetime | None) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return fmt_dt(value, "%d.%m.%Y")
    return value.strftime("%d.%m.%Y")


templates.env.filters["dt"] = fmt_dt
templates.env.filters["d"] = fmt_date


def _static_version() -> str:
    h = hashlib.sha1()
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()[:10]


STATIC_VERSION = _static_version()
templates.env.globals["static_v"] = STATIC_VERSION


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "text": message})


async def render(
    request: Request,
    name: str,
    session: AsyncSession,
    status_code: int = 200,
    **ctx,
):
    settings = get_settings()
    ctx.update(
        request=request,
        settings=settings,
        nav_categories=await catalog.categories(session),
        cart_count=cart_count(request),
        csrf=csrf_token(request),
        flashes=request.session.pop("flash", []),
        canonical=ctx.get("canonical") or f"{settings.site_url}{request.url.path}",
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
