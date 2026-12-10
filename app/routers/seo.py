from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.services import catalog

router = APIRouter(include_in_schema=False)


@router.get("/robots.txt")
async def robots():
    site = get_settings().site_url
    body = "\n".join(
        [
            "User-agent: *",
            "Disallow: /cart",
            "Disallow: /checkout",
            "Disallow: /order/",
            "Disallow: /account",
            "Disallow: /auth/",
            "Disallow: /api/",
            "Disallow: /search",
            f"Sitemap: {site}/sitemap.xml",
            "",
        ]
    )
    return PlainTextResponse(body)


@router.get("/sitemap.xml")
async def sitemap(session: AsyncSession = Depends(get_session)):
    site = get_settings().site_url
    cats, products = await catalog.sitemap_entries(session)
    urls = [f"{site}/", f"{site}/delivery-payment", f"{site}/privacy"]
    urls += [f"{site}/catalog/{c.slug}" for c in cats]
    urls += [f"{site}/product/{p.slug}" for p in products]
    body = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    body += [f"<url><loc>{escape(u)}</loc></url>" for u in urls]
    body.append("</urlset>")
    return Response("\n".join(body), media_type="application/xml")
