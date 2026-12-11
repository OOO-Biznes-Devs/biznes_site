"""CRM через HTTP: вход, роли, CSRF, страницы, отгрузка через форму, экспорт, REST API."""

import os
import re

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import AuditLog, Order, Payment, Staff
from app.services import workflow
from app.services.orders import create_order
from app.services.staff import create_staff, hash_password, verify_password
from app.services.workflow import Actor
from tests.conftest import CSRF_RE
from tests.test_orders import data

PASSWORD = "very-secret-pass"


async def add_staff(session, login, role):
    st = await create_staff(session, login=login, name=login.title(), role=role, password=PASSWORD)
    await session.commit()
    return st.id


async def login(client, login_name, password=PASSWORD):
    page = await client.get("/crm/login")
    token = CSRF_RE.search(page.text).group(1)
    return await client.post(
        "/crm/login", data={"csrf_token": token, "login": login_name, "password": password, "next": "/crm/orders"}
    )


async def csrf(client, url="/crm"):
    resp = await client.get(url)
    return CSRF_RE.search(resp.text).group(1)


def test_password_hash():
    h = hash_password("correct horse battery")
    assert h.startswith("scrypt$") and verify_password("correct horse battery", h)
    assert not verify_password("wrong", h) and not verify_password("x", "garbage")


async def test_login_required_and_wrong_password(client, session):
    r = await client.get("/crm/orders")
    assert r.status_code == 303 and r.headers["location"].startswith("/crm/login?next=")
    await add_staff(session, "anna", "manager")
    r = await login(client, "anna", "nope-nope-nope")
    assert r.status_code == 401 and "Невірний логін" in r.text
    r = await login(client, "ANNA")
    assert r.status_code == 303 and r.headers["location"] == "/crm/orders"
    assert (await client.get("/crm/orders")).status_code == 200
    actions = (await session.scalars(select(AuditLog.action))).all()
    assert "crm.login_failed" in actions and "crm.login" in actions


async def test_login_throttled(client, session):
    await add_staff(session, "bob", "manager")
    for _ in range(5):
        await login(client, "bob", "bad-password-x")
    r = await login(client, "bob")
    assert r.status_code == 429


async def test_blocked_staff_logged_out(client, session):
    sid = await add_staff(session, "olga", "manager")
    await login(client, "olga")
    assert (await client.get("/crm")).status_code == 200
    st = await session.get(Staff, sid)
    st.is_active = False
    await session.commit()
    assert (await client.get("/crm")).status_code == 303


async def test_roles(client, session):
    await add_staff(session, "keeper", "warehouse")
    await login(client, "keeper")
    assert (await client.get("/crm/stock")).status_code == 200
    assert (await client.get("/crm/finance")).status_code == 403
    assert (await client.get("/crm/audit")).status_code == 403
    assert (await client.get("/crm/staff")).status_code == 403
    token = await csrf(client)
    r = await client.post("/crm/staff", data={"csrf_token": token, "login": "x", "role": "owner", "password": "p" * 12})
    assert r.status_code == 403


async def test_csrf_required(client, session, catalog):
    await add_staff(session, "own", "owner")
    await login(client, "own")
    order = await create_order(session, {catalog["black"]: 1}, data())
    r = await client.post(f"/crm/orders/{order.number}/confirm", data={"csrf_token": "bad"})
    assert r.status_code == 403


async def test_all_pages_render(client, session, catalog):
    await add_staff(session, "own", "owner")
    await login(client, "own")
    order = await create_order(session, {catalog["black"]: 2, catalog["white"]: 1}, data())
    number, pid, cid = order.number, None, order.customer_id
    from app.models import Product

    pid = await session.scalar(select(Product.id).limit(1))
    urls = [
        "/crm", "/crm/orders", "/crm/orders?status=created&q=097", f"/crm/orders/{number}", "/crm/stock",
        "/crm/stock?only=low", "/crm/stock/movements", "/crm/stock/receipt", "/crm/stock/inventory",
        "/crm/stock/import", "/crm/products", "/crm/products/new", f"/crm/products/{pid}", "/crm/customers",
        f"/crm/customers/{cid}", "/crm/finance", "/crm/finance/cod", "/crm/finance/report", "/crm/audit",
        "/crm/staff",
    ]  # fmt: skip
    for url in urls:
        r = await client.get(url)
        assert r.status_code == 200, url
        assert "Traceback" not in r.text
    for url in ["/crm/orders", "/crm/stock", "/crm/stock/movements", "/crm/customers", "/crm/finance",
                "/crm/finance/report", "/crm/audit"]:  # fmt: skip
        x = await client.get(url + "?export=xlsx")
        assert x.status_code == 200 and x.content[:2] == b"PK", url
        c = await client.get(url + "?export=csv")
        assert c.status_code == 200 and c.content.startswith("﻿".encode()), url
    assert (await client.get("/crm/stock/import/template")).content[:2] == b"PK"


async def test_order_flow_through_crm(client, session, catalog):
    await add_staff(session, "mgr", "manager")
    await login(client, "mgr")
    order = await create_order(session, {catalog["black"]: 3}, data(method="full"))
    number, oid, item_id = order.number, order.id, order.items[0].id
    url = f"/crm/orders/{number}"

    token = await csrf(client, url)
    r = await client.post(url + "/payment", data={
        "csrf_token": token, "kind": "payment", "channel": "bank", "amount": "1938,00", "paid_on": "2026-12-10",
        "confirm": "1",
    })  # fmt: skip
    assert r.status_code == 303
    o = await session.get(Order, oid, populate_existing=True)
    assert o.status == "paid"
    assert (await session.scalar(select(Payment.amount))) == 1938

    page = await client.get(url)
    assert "До відвантаження" in page.text and 'name="ship_' in page.text
    r = await client.post(url + "/ship", data={"csrf_token": token, f"ship_{item_id}": "2", "ttn": "20450000000777"})
    assert r.status_code == 303
    page = await client.get(url)
    assert "Відвантаження проведено" in page.text and f"{number}/1" in page.text
    o = await session.get(Order, oid, populate_existing=True)
    assert o.status == "paid" and o.items[0].qty_shipped == 2

    # Отгрузить больше остатка нельзя — сообщение, статус не меняется
    await client.post(url + "/ship", data={"csrf_token": token, f"ship_{item_id}": "5"})
    assert "від 0 до 1" in (await client.get(url)).text
    await client.post(url + "/ship", data={"csrf_token": token, f"ship_{item_id}": "1"})
    o = await session.get(Order, oid, populate_existing=True)
    assert o.status == "shipped"
    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "order.shipped"))
    assert entry.actor_type == "user" and entry.source == "crm"


async def test_bot_paid_order_cannot_be_cancelled_in_crm(client, session, catalog):
    await add_staff(session, "mgr", "manager")
    await login(client, "mgr")
    order = await create_order(session, {catalog["black"]: 1}, data())
    number, oid = order.number, order.id
    await workflow.confirm_payment(session, oid, 111)
    token = await csrf(client)
    await client.post(f"/crm/orders/{number}/cancel", data={"csrf_token": token, "reason": "x"})
    assert "не можна скасувати" in (await client.get(f"/crm/orders/{number}")).text
    assert (await session.get(Order, oid, populate_existing=True)).status == "paid"


async def test_receipt_and_product_create(client, session, catalog):
    await add_staff(session, "own", "owner")
    await login(client, "own")
    token = await csrf(client)
    r = await client.post("/crm/products/new", data={"csrf_token": token, "name": "ABS Esun", "brand": "eSun",
                                                     "new_category": "ABS", "is_active": "1"})  # fmt: skip
    assert r.status_code == 303
    purl = r.headers["location"]
    r = await client.post(purl + "/variants", data={"csrf_token": token, "sku": "ABS-BLK", "color_name": "Black",
                                                    "price": "599", "is_active": "1"})  # fmt: skip
    assert "Варіант ABS-BLK додано" in (await client.get(purl)).text
    r = await client.post("/crm/stock/receipt", data={"csrf_token": token, "reason": "Накладна 1",
                                                      "sku": ["ABS-BLK", ""], "qty": ["7", ""]})  # fmt: skip
    assert r.status_code == 303
    page = await client.get("/crm/stock?q=ABS")
    assert re.search(r"ABS-BLK.*?<b[^>]*>7</b>", page.text, re.S)
    r = await client.post("/crm/stock/receipt", data={"csrf_token": token, "sku": "NOPE", "qty": "1"})
    assert "не знайдено" in (await client.get("/crm/stock/receipt")).text


@pytest.fixture
def api_token():
    token = "t" * 32
    os.environ["API_TOKENS"] = f"erp:{token}"
    get_settings.cache_clear()
    yield token
    os.environ.pop("API_TOKENS")
    get_settings.cache_clear()


async def test_api(client, session, catalog, api_token):
    assert (await client.get("/api/v1/stock")).status_code == 401
    assert (await client.get("/api/v1/stock", headers={"Authorization": "Bearer wrong"})).status_code == 401
    h = {"Authorization": f"Bearer {api_token}"}
    order = await create_order(session, {catalog["black"]: 2}, data())
    stock = (await client.get("/api/v1/stock", headers=h)).json()
    assert {"sku": "PETG-BLK", "on_hand": 12, "reserved": 2, "available": 10} in stock
    orders = (await client.get("/api/v1/orders?status=created", headers=h)).json()
    assert orders[0]["number"] == order.number
    one = (await client.get(f"/api/v1/orders/{order.number}", headers=h)).json()
    assert one["items"][0]["qty_remaining"] == 2
    assert (await client.get("/api/v1/customers?phone=0671234567", headers=h)).status_code == 200
    assert len((await client.get("/api/v1/products", headers=h)).json()) == 3
    assert (await client.get("/api/v1/docs", headers=h)).status_code == 200
    await workflow.confirm_payment(session, order.id, Actor("api", None, "api"))
