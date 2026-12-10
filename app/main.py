import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.db import SessionLocal
from app.logging_setup import setup_logging
from app.routers import account, api_np, pages, seo, shop
from app.services.auth import current_account
from app.web import STATIC_DIR, render

log = logging.getLogger("app")


def create_app() -> FastAPI:
    settings = get_settings()
    setup_logging()
    app = FastAPI(title=settings.site_name, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="sid",
        max_age=60 * 60 * 24 * 30,
        same_site="lax",
        https_only=settings.session_https_only,
    )
    # В проде статику отдаёт nginx; это — для локальной разработки.
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    for r in (pages.router, shop.router, account.router, account.tg_router, api_np.router, seo.router):
        app.include_router(r)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if 300 <= exc.status_code < 400 and exc.headers and "Location" in exc.headers:
            return RedirectResponse(exc.headers["Location"], status_code=exc.status_code)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        return await _error_page(request, exc.status_code, exc.detail)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception):
        log.exception("Unhandled error on %s", request.url.path)
        return JSONResponse({"error": "Внутрішня помилка"}, status_code=500)

    return app


async def _error_page(request: Request, status: int, detail: str | None):
    async with SessionLocal() as session:
        account = await current_account(request, session)
        title = "Сторінку не знайдено" if status == 404 else "Помилка"
        message = detail if status != 404 and isinstance(detail, str) else None
        return await render(
            request,
            "error.html",
            session,
            account,
            status_code=status,
            title=title,
            message=message,
            noindex=True,
        )


app = create_app()
