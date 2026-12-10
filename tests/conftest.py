import os
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:5433/shop_test")
os.environ.update(
    DATABASE_URL=TEST_DB,
    DB_NULLPOOL="1",
    SECRET_KEY="test-secret",
    SESSION_HTTPS_ONLY="0",
    SITE_URL="http://testserver",
    NP_API_KEY="test-np-key",
    TELEGRAM_LOGIN_BOT_USERNAME="test_shop_bot",
    TELEGRAM_LOGIN_BOT_TOKEN="123456:TEST",
    ORDER_NUMBER_PREFIX="S-",
)

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import Brand, Category, Product, Stock, Variant  # noqa: E402

CITY_REF = "8d5a980d-391c-11dd-90d9-001a92567626"
WH_REF = "1ec09d88-e1c2-11e3-8c4a-0050568002cf"
OTHER_REF = "00000000-0000-0000-0000-000000000000"


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    """Чистая схема + все миграции (проверяет и сами миграции)."""
    import asyncio

    async def reset():
        eng = create_async_engine(TEST_DB, poolclass=NullPool)
        async with eng.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await eng.dispose()

    asyncio.run(reset())
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        check=True,
        env=os.environ | {"PYTHONPATH": str(ROOT)},
        capture_output=True,
    )


@pytest.fixture(autouse=True)
async def clean_db():
    eng = create_async_engine(TEST_DB, poolclass=NullPool)
    async with eng.begin() as conn:
        tables = (
            await conn.execute(
                text(
                    "SELECT string_agg(quote_ident(tablename), ',') FROM pg_tables "
                    "WHERE schemaname='public' AND tablename <> 'alembic_version'"
                )
            )
        ).scalar()
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        await conn.execute(text("ALTER SEQUENCE order_number_seq RESTART WITH 1"))
    await eng.dispose()
    yield


@pytest.fixture
async def session():
    async with SessionLocal() as s:
        yield s


@pytest.fixture
async def catalog(session):
    """PETG Sunlu (Grey: 1 шт, Black: 12 шт), PLA під замовлення (0 шт), TPU без залишку."""
    petg = Category(name="PETG", slug="petg", description="", sort=1, is_active=True)
    pla = Category(name="PLA", slug="pla", description="", sort=2, is_active=True)
    sunlu = Brand(name="Sunlu", slug="sunlu")
    p1 = Product(name="PETG Sunlu", slug="petg-sunlu", category=petg, brand=sunlu, description="", is_active=True)
    p2 = Product(name="PLA Basic", slug="pla-basic", category=pla, brand=sunlu, description="", is_active=True)
    p3 = Product(name="TPU Flex", slug="tpu-flex", category=petg, brand=None, description="", is_active=True)
    grey = Variant(
        product=p1,
        sku="PETG-GRY",
        color_name="Grey",
        color_hex="#888888",
        diameter_mm=Decimal("1.75"),
        weight_g=1000,
        price=Decimal("646.00"),
        price_wholesale=Decimal("590.00"),
        allow_preorder=False,
        is_active=True,
    )
    black = Variant(
        product=p1,
        sku="PETG-BLK",
        color_name="Black",
        color_hex="#111111",
        diameter_mm=Decimal("1.75"),
        weight_g=1000,
        price=Decimal("646.00"),
        price_wholesale=None,
        allow_preorder=False,
        is_active=True,
    )
    white = Variant(
        product=p2,
        sku="PLA-WHT",
        color_name="White",
        diameter_mm=Decimal("1.75"),
        weight_g=1000,
        price=Decimal("520.00"),
        allow_preorder=True,
        is_active=True,
    )
    red = Variant(
        product=p3, sku="TPU-RED", color_name="Red", price=Decimal("890.00"), allow_preorder=False, is_active=True
    )
    session.add_all([grey, black, white, red])
    await session.flush()
    session.add_all(
        [
            Stock(variant_id=grey.id, on_hand=1, reserved=0),
            Stock(variant_id=black.id, on_hand=12, reserved=0),
            Stock(variant_id=white.id, on_hand=0, reserved=0),
            Stock(variant_id=red.id, on_hand=0, reserved=0),
        ]
    )
    await session.commit()
    return {"grey": grey.id, "black": black.id, "white": white.id, "red": red.id}


@pytest.fixture
async def client():
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        yield c


CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


async def get_csrf(client, url: str = "/account/login") -> str:
    resp = await client.get(url, follow_redirects=True)
    m = CSRF_RE.search(resp.text)
    assert m, f"no csrf on {url}"
    return m.group(1)
