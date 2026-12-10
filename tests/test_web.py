import re

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import Notification, Order, Stock, StockSubscription
from tests.conftest import CITY_REF, OTHER_REF, WH_REF, get_csrf
from tests.test_novaposhta import np_router


async def add(client, csrf, vid, qty=1):
    return await client.post("/cart/add", data={"variant_id": vid, "qty": qty, "csrf_token": csrf})


def checkout_form(csrf, **over):
    form = {
        "csrf_token": csrf,
        "first_name": "Іван",
        "last_name": "Іванов",
        "phone": "+380 (97) 027-22-22",
        "delivery_method": "np",
        "np_city_ref": CITY_REF,
        "np_city_name": "Київ",
        "np_warehouse_ref": WH_REF,
        "np_warehouse_name": "Відділення №1",
        "up_city": "",
        "up_branch": "",
        "payment_method": "",
        "comment": "",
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
        assert order.recipient_phone == "+380970272222"
        assert order.branch_name.startswith("Відділення №1:")
        assert order.payment_method is None  # оплата необязательна
        n = await s.scalar(select(Notification))
        assert (n.bot, n.kind, n.order_id) == ("manager", "order_card", order.id)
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
        r = await client.post(
            "/checkout", data=checkout_form(csrf, phone="123", first_name="", np_warehouse_ref=OTHER_REF)
        )
    assert r.status_code == 422
    assert "Невірний номер телефону" in r.text
    assert "Відділення не знайдено в цьому місті" in r.text
    assert "Вкажіть ім&#39;я" in r.text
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
        assert order.np_verified is False and order.city_name == "Київ"


async def test_pickup_needs_no_address(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    form = checkout_form(csrf, delivery_method="pickup", np_city_ref="", np_warehouse_ref="", payment_method="cod")
    r = await client.post("/checkout", data=form)
    assert r.status_code == 303
    async with SessionLocal() as s:
        order = await s.scalar(select(Order))
        assert (order.delivery_method, order.city_name, order.np_city_ref) == ("pickup", "", None)


async def test_ukrposhta_only_full_prepayment(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    base = dict(delivery_method="ukrposhta", np_city_ref="", np_warehouse_ref="", up_city="Львів", up_branch="79000")
    r = await client.post("/checkout", data=checkout_form(csrf, payment_method="cod", **base))
    assert r.status_code == 422 and "повної передоплати" in r.text
    r = await client.post("/checkout", data=checkout_form(csrf, payment_method="", **base))
    assert r.status_code == 303
    async with SessionLocal() as s:
        order = await s.scalar(select(Order))
        assert (order.payment_method, order.city_name, order.branch_name) == ("full", "Львів", "79000")


async def test_checkout_form_remembers_customer(client, catalog):
    csrf = await get_csrf(client)
    await add(client, csrf, catalog["black"], 1)
    with np_router():
        await client.post("/checkout", data=checkout_form(csrf))
    await add(client, csrf, catalog["black"], 1)
    r = await client.get("/checkout")
    assert 'value="Іванов"' in r.text and "Оформити" in r.text


async def test_no_account_pages(client, catalog):
    for url in ("/account", "/account/login", "/account/register", "/auth/telegram"):
        assert (await client.get(url)).status_code == 404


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
