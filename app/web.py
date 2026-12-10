"""Шаблоны и общий контекст страниц."""

import hashlib
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Account
from app.services import catalog
from app.services.auth import csrf_token, telegram_enabled
from app.services.cart import cart_count
from app.services.utils import fmt_money

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.filters["money"] = fmt_money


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
    account: Account | None,
    status_code: int = 200,
    **ctx,
):
    settings = get_settings()
    ctx.update(
        request=request,
        settings=settings,
        nav_categories=await catalog.categories(session),
        cart_count=cart_count(request),
        account=account,
        csrf=csrf_token(request),
        flashes=request.session.pop("flash", []),
        telegram_login=telegram_enabled(),
        canonical=ctx.get("canonical") or f"{settings.site_url}{request.url.path}",
    )
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
