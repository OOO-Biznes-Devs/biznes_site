import re

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import Account, Order, Stock, StockSubscription
from tests.conftest import CITY_REF, OTHER_REF, WH_REF, get_csrf
from tests.test_novaposhta import np_router


async def add(client, csrf, vid, qty=1):
    return await client.post("/cart/add", data={"variant_id": vid, "qty": qty, "csrf_token": csrf})


def checkout_form(csrf, **over):
    form = {
        "csrf_token": csrf,
        "last_name": "Шевченко",
        "first_name": "Тарас",
        "middle_name": "",
        "phone": "067 123 45 67",
        "email": "",
        "np_city_ref": CITY_REF,
        "np_city_name": "Київ",
        "np_warehouse_ref": WH_REF,
        "np_warehouse_name": "Відділення №1",
        "payment_method": "prepay",
        "comment": "",
        "agree": "1",
    }
    return form | over


async def test_pages_render(client, catalog):
    for url in [
        "/",
        "/catalog/petg",
        "/catalog/petg?color=Grey&in_stock=1",
        "/product/petg-sunlu",
        "/product/pla-basic",
        "/search?q=sunlu",
        "/privacy",
        "/delivery-payment",
        "/account/login",
        "/account/register",
        "/cart",
    ]:
        r = await client.get(url)
        assert r.status_code == 200, url
    r = await client.get("/product/petg-sunlu?sku=PETG-GRY")
    assert "В наявності: 1 шт" in r.text
    assert '"availability": "https://schema.org/InStock"' in r.text
    r = await client.get("/product/tpu-flex")
    assert "Повідомити про появу" in r.text and "До кошика" not in r.text
    r = await client.get("/product/pla-basic")
    assert "Під замовлення" in r.text
    assert (await client.get("/product/nope")).status_code == 404


async def test_catalog_filter_and_in_stock(client, catalog):
    r = await client.get("/catalog/petg?in_stock=1")
    assert "PETG Sunlu" in r.text and "TPU Flex" not in r.text
    assert 'name="robots" content="noindex' in r.text
    r = await client.get("/catalog/petg?color=Red")
    assert "TPU Flex" in r.text and "PETG Sunlu" not in r.text


async def test_seo(client, catalog):
    r = await client.get("/sitemap.xml")
    assert "<loc>http://testserver/product/petg-sunlu</loc>" in r.text
    assert "<loc>http://testserver/catalog/pla</loc>" in r.text
    r = await client.get("/robots.txt")
    assert "Disallow: /checkout" in r.text and "Sitemap: http://testserver/sitemap.xml" in r.text


async def test_post_without_csrf_rejected(client, catalog):
    r = await client.post("/cart/add", data={"variant_id": catalog["black"], "qty": 1})
    assert r.status_code == 403


async def test_cart_clamps_to_stock_and_rejects_out(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["grey"], 5)
    await add(client, csrf, catalog["red"], 1)
    r = await client.get("/cart")
    assert "PETG Sunlu Grey" in r.text and "TPU Flex" not in r.text
    assert re.search(r'class="qty-val">1<', r.text)


async def test_full_checkout_flow(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 2)
    with np_router():
        r = await client.post("/checkout", data=checkout_form(csrf))
    assert r.status_code == 303 and r.headers["location"] == "/order/S-000001"
    r = await client.get("/order/S-000001")
    assert "Замовлення S-000001 на 1292.00 грн — усе є в наявності" in r.text
    assert "Київ (Київська обл.)" in r.text  # название города берётся из НП, а не из формы
    async with SessionLocal() as s:
        order = await s.scalar(select(Order))
        assert order.recipient_phone == "+380671234567"
        assert order.np_warehouse_name.startswith("Відділення №1:")
        assert (await s.get(Stock, catalog["black"])).reserved == 2
    assert "badge" not in (await client.get("/cart")).text  # корзина очищена


async def test_order_page_hidden_from_others(client, catalog):
    import httpx

    from app.main import app

    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    with np_router():
        await client.post("/checkout", data=checkout_form(csrf))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as other:
        assert (await other.get("/order/S-000001")).status_code == 404


async def test_checkout_validation_errors(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    with np_router():
        r = await client.post("/checkout", data=checkout_form(csrf, phone="123", agree="", np_warehouse_ref=OTHER_REF))
    assert r.status_code == 422
    assert "Невірний номер телефону" in r.text
    assert "Відділення не знайдено в цьому місті" in r.text
    assert "Потрібна згода" in r.text
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Order)) == 0


async def test_checkout_stock_changed_meanwhile(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["grey"], 1)
    async with SessionLocal() as s:  # кто-то другой зарезервировал последнюю
        (await s.get(Stock, catalog["grey"])).reserved = 1
        await s.commit()
    with np_router():
        r = await client.post("/checkout", data=checkout_form(csrf))
    # корзина пересчитана: товара нет — возврат в корзину
    assert r.status_code == 303 and r.headers["location"] == "/cart"
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Order)) == 0


async def test_np_unavailable_order_accepted_unverified(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    with np_router(fail=True):
        r = await client.post("/checkout", data=checkout_form(csrf))
    assert r.status_code == 303
    async with SessionLocal() as s:
        order = await s.scalar(select(Order))
        assert order.np_verified is False and order.np_city_name == "Київ"


async def test_register_login_and_own_orders(client, catalog):
    csrf = await get_csrf(client, "/account/register")
    r = await client.post(
        "/account/register",
        data={
            "csrf_token": csrf,
            "first_name": "Олена",
            "phone": "0501234567",
            "password": "password123",
            "password2": "password123",
            "agree": "1",
        },
    )
    assert r.status_code == 303
    csrf = await get_csrf(client, "/account")  # токен сменился при входе
    await add(client, csrf, catalog["black"], 1)
    with np_router():
        await client.post("/checkout", data=checkout_form(csrf))
    r = await client.get("/account")
    assert "S-000001" in r.text

    # повторная регистрация того же номера запрещена
    await client.post("/account/logout", data={"csrf_token": csrf})
    csrf = await get_csrf(client, "/account/register")
    r = await client.post(
        "/account/register",
        data={
            "csrf_token": csrf,
            "first_name": "X",
            "phone": "+380501234567",
            "password": "password123",
            "password2": "password123",
            "agree": "1",
        },
    )
    assert r.status_code == 422 and "уже зареєстровано" in r.text

    r = await client.post(
        "/account/login", data={"csrf_token": csrf, "phone": "050 123 45 67", "password": "wrong-pass"}
    )
    assert r.status_code == 401
    r = await client.post(
        "/account/login", data={"csrf_token": csrf, "phone": "050 123 45 67", "password": "password123"}
    )
    assert r.status_code == 303


async def test_guest_order_not_visible_in_account_with_same_phone(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    with np_router():
        await client.post("/checkout", data=checkout_form(csrf, phone="0501234567"))
    csrf = await get_csrf(client, "/account/register")
    await client.post(
        "/account/register",
        data={
            "csrf_token": csrf,
            "first_name": "Чужий",
            "phone": "0501234567",
            "password": "password123",
            "password2": "password123",
            "agree": "1",
        },
    )
    r = await client.get("/account")
    assert "Замовлень ще немає" in r.text


async def test_wholesale_price_shown_only_after_login(client, catalog):
    async with SessionLocal() as s:
        from app.services.auth import hash_password

        s.add(Account(phone="+380509998877", password_hash=hash_password("password123"), price_type="wholesale"))
        await s.commit()
    assert "590.00 грн" not in (await client.get("/product/petg-sunlu?sku=PETG-GRY")).text
    csrf = await get_csrf(client)
    await client.post("/account/login", data={"csrf_token": csrf, "phone": "0509998877", "password": "password123"})
    r = await client.get("/product/petg-sunlu?sku=PETG-GRY")
    assert "590.00 грн" in r.text and "<s>646.00 грн</s>" in r.text


async def test_telegram_login_creates_account(client, catalog):
    import time

    from tests.test_units import _tg_sign

    params = _tg_sign(
        {"id": "777", "first_name": "Taras", "username": "taras", "auth_date": str(int(time.time()))}, "123456:TEST"
    )
    r = await client.get("/auth/telegram", params=params)
    assert r.status_code == 303 and r.headers["location"] == "/account"
    assert "@taras" in (await client.get("/account")).text
    bad = params | {"id": "778"}
    r = await client.get("/auth/telegram", params=bad)
    assert r.headers["location"] == "/account/login"


async def test_subscribe_back_in_stock(client, catalog):
    csrf = await get_csrf(client)
    for _ in range(2):
        r = await client.post(
            "/subscribe", data={"variant_id": catalog["red"], "contact": "067 123 45 67", "csrf_token": csrf}
        )
        assert r.status_code == 303
    async with SessionLocal() as s:
        subs = (await s.scalars(select(StockSubscription))).all()
        assert [x.contact for x in subs] == ["+380671234567"]  # без дублей
