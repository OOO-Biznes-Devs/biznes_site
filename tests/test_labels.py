"""ТТН и наклейка: менеджер вносит после оплаты, кладовщик получает файл и список «що пакувати»."""

import os

import pytest
from sqlalchemy import select

from app.bots.sender import process_outbox
from app.config import get_settings
from app.models import AuditLog, Notification, Order
from app.services import labels, stock, workflow
from app.services.orders import create_order
from app.services.workflow import Actor, WorkflowError
from tests.conftest import CSRF_RE
from tests.test_bots import IDS, FakeBot
from tests.test_crm_web import add_staff, login
from tests.test_orders import data

PDF = b"%PDF-1.4\n%fake label\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20
CRM = Actor("user", None, "crm")
TTN = "20450012345678"


class DocBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.docs: list[tuple[int, str, str]] = []

    async def send_document(self, chat_id, document, **kw):
        self.docs.append((chat_id, document.filename, kw.get("caption", "")))


@pytest.fixture(autouse=True)
def labels_dir(tmp_path):
    os.environ["LABELS_DIR"] = str(tmp_path)
    get_settings.cache_clear()
    yield tmp_path
    os.environ.pop("LABELS_DIR")
    get_settings.cache_clear()


async def make_order(session, catalog, pay=True):
    order = await create_order(session, {catalog["black"]: 3, catalog["grey"]: 1}, data())
    oid = order.id
    if pay:
        await workflow.confirm_payment(session, oid, 111)
    await session.execute(Notification.__table__.delete())
    await session.commit()
    return oid


def test_ttn_and_file_validation():
    assert labels.normalize_ttn("20 4500 1234 5678") == TTN
    assert labels.normalize_ttn("") == ""
    for bad in ("123", "2045abc0012345", "1" * 25):
        with pytest.raises(WorkflowError):
            labels.normalize_ttn(bad)
    assert labels.file_kind(PDF) == "pdf" and labels.file_kind(PNG) == "png"
    with pytest.raises(WorkflowError, match="PDF, PNG або JPG"):
        labels.file_kind(b"<html><script>")


async def test_ttn_only_after_payment(session, catalog, labels_dir):
    oid = await make_order(session, catalog, pay=False)
    with pytest.raises(WorkflowError, match="після підтвердження оплати"):
        await labels.set_label(session, oid, TTN, CRM, body=PDF, file_name="a.pdf")
    assert list(labels_dir.iterdir()) == []  # файл не остался
    assert (await session.scalars(select(Notification))).all() == []


async def test_label_sent_to_warehouse_with_packing_list(session, catalog, labels_dir):
    oid = await make_order(session, catalog)
    order = await labels.set_label(session, oid, TTN, CRM, body=PDF, file_name="наліпка.pdf")
    assert order.ttn == TTN and order.label_name == "наліпка.pdf"
    files = list(labels_dir.iterdir())
    assert len(files) == 1 and files[0].read_bytes() == PDF

    wh, mgr = DocBot(), DocBot()
    await process_outbox(session, {"manager": mgr, "warehouse": wh}, IDS)
    assert len(wh.docs) == 1
    chat, fname, caption = wh.docs[0]
    assert chat == 221 and fname == f"ttn-{order.number}.pdf"
    assert f"Наліпка {order.number} · ТТН {TTN}" in caption
    assert "Що пакувати" in caption and "PETG-BLK" in caption and "<b>3 шт</b>" in caption
    assert "Всього: 4 шт" in caption and "646" not in caption  # без цен
    entry = await session.scalar(select(AuditLog).where(AuditLog.action == "order.label_set"))
    assert entry.data["ttn"] == TTN

    # Замена файла: старый удаляется, кладовщик получает «Оновлено»
    await labels.set_label(session, oid, "", CRM, body=PNG, file_name="new.png")
    files = list(labels_dir.iterdir())
    assert len(files) == 1 and files[0].suffix == ".png"
    await process_outbox(session, {"manager": mgr, "warehouse": wh}, IDS)
    assert "Оновлено" in wh.docs[-1][2] and TTN in wh.docs[-1][2]  # ТТН сохранился

    # Отгрузка подставляет ТТН из заказа
    order = await session.get(Order, oid, populate_existing=True)
    sh = await stock.ship(session, oid, {i.id: i.qty_remaining for i in order.items}, CRM)
    assert sh.ttn == TTN
    with pytest.raises(WorkflowError, match="Відправлене"):
        await labels.set_label(session, oid, TTN, CRM)


async def test_ttn_without_file_sends_text(session, catalog):
    oid = await make_order(session, catalog)
    await labels.set_label(session, oid, TTN, 111)  # из бота — Telegram ID
    wh = DocBot()
    await process_outbox(session, {"warehouse": wh}, IDS)
    assert wh.docs == [] and "Файл наліпки ще не додано" in wh.sent[0][1]
    with pytest.raises(WorkflowError, match="Вкажіть ТТН або"):
        await labels.set_label(session, oid, "", 111)


async def test_crm_upload_and_download(client, session, catalog):
    oid = await make_order(session, catalog)
    number = (await session.get(Order, oid)).number
    await add_staff(session, "keeper", "warehouse")
    await add_staff(session, "mgr", "manager")

    await login(client, "keeper")
    page = await client.get(f"/crm/orders/{number}")
    token = CSRF_RE.search(page.text).group(1)
    r = await client.post(f"/crm/orders/{number}/label", data={"csrf_token": token, "ttn": TTN})
    assert r.status_code == 403  # кладовщик ТТН не вносит

    await login(client, "mgr")
    page = await client.get(f"/crm/orders/{number}")
    assert "ТТН і наліпка" in page.text
    token = CSRF_RE.search(page.text).group(1)
    r = await client.post(
        f"/crm/orders/{number}/label",
        data={"csrf_token": token, "ttn": TTN},
        files={"file": ("label.pdf", PDF, "application/pdf")},
    )
    assert r.status_code == 303
    page = await client.get(f"/crm/orders/{number}")
    assert "кладовщик отримає їх у боті" in page.text and "label.pdf" in page.text
    f = await client.get(f"/crm/orders/{number}/label")
    assert f.status_code == 200 and f.content == PDF and f.headers["content-type"] == "application/pdf"

    # Не PDF/картинка — отказ с сообщением
    await client.post(
        f"/crm/orders/{number}/label",
        data={"csrf_token": token, "ttn": TTN},
        files={"file": ("x.pdf", b"<html>", "application/pdf")},
    )
    assert "PDF, PNG або JPG" in (await client.get(f"/crm/orders/{number}")).text
