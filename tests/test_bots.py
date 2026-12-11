from types import SimpleNamespace

from sqlalchemy import select

from app.bots.cards import OrderCb, keyboard, order_text
from app.bots.sender import process_outbox
from app.models import Notification, TgMessage
from app.services import workflow
from app.services.orders import create_order
from tests.test_orders import data


class FakeBot:
    def __init__(self, fail_chats=()):
        self.sent: list[tuple[int, str, object]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.fail_chats = set(fail_chats)
        self._id = 100

    async def send_message(self, chat_id, text, **kw):
        if chat_id in self.fail_chats:
            raise RuntimeError("network down")
        self._id += 1
        self.sent.append((chat_id, text, kw.get("reply_markup")))
        return SimpleNamespace(message_id=self._id)

    async def edit_message_text(self, text, chat_id, message_id, **kw):
        self.edited.append((chat_id, message_id, text))


IDS = {"manager": [111, 112], "warehouse": [221]}


def buttons(markup):
    return [OrderCb.unpack(b.callback_data).action for row in markup.inline_keyboard for b in row] if markup else []


async def test_new_order_card_to_all_managers(session, catalog):
    order = await create_order(session, {catalog["black"]: 2}, data(method="advance"))
    mgr, wh = FakeBot(), FakeBot()
    assert await process_outbox(session, {"manager": mgr, "warehouse": wh}, IDS) == 1
    assert [c for c, _, _ in mgr.sent] == [111, 112] and wh.sent == []
    text = mgr.sent[0][1]
    assert "🆕 Нове замовлення" in text and "S-000001" in text
    assert "Іванов" not in text and "Тарас Шевченко" in text
    assert "аванс 500.00 грн, решта 792.00 грн" in text
    assert buttons(mgr.sent[0][2]) == ["confirm", "pay", "cancel"]
    assert len((await session.scalars(select(TgMessage))).all()) == 2
    # повторно не отправляется
    assert await process_outbox(session, {"manager": mgr, "warehouse": wh}, IDS) == 0
    assert order.id


async def test_payment_flow_updates_cards_and_notifies_warehouse(session, catalog):
    order = await create_order(session, {catalog["black"]: 1}, data())
    mgr, wh = FakeBot(), FakeBot()
    bots = {"manager": mgr, "warehouse": wh}
    await process_outbox(session, bots, IDS)
    await workflow.confirm_payment(session, order.id, 111)
    await process_outbox(session, bots, IDS)
    # карточки менеджеров обновлены (без кнопок), кладовщику пришёл заказ
    assert len(mgr.edited) == 2 and "Оплачене" in mgr.edited[0][2]
    assert [c for c, _, _ in wh.sent] == [221]
    wh_text = wh.sent[0][1]
    assert "📦 Зібрати замовлення" in wh_text and "× 646" not in wh_text  # кладовщику без цен
    assert buttons(wh.sent[0][2]) == ["done", "missing"]


async def test_failed_send_is_retried_without_duplicates(session, catalog):
    await create_order(session, {catalog["black"]: 1}, data())
    mgr = FakeBot(fail_chats={112})
    assert await process_outbox(session, {"manager": mgr}, IDS) == 0
    n = await session.scalar(select(Notification))
    assert n.status == "pending" and n.attempts == 1 and "network down" in n.last_error
    assert n.payload["done"] == [111]
    mgr.fail_chats.clear()
    n.next_attempt_at = n.created_at  # не ждём бэкоффа
    await session.commit()
    assert await process_outbox(session, {"manager": mgr}, IDS) == 1
    assert [c for c, _, _ in mgr.sent] == [111, 112]  # 111 не получил дубль


async def test_unconfigured_bot_keeps_queue(session, catalog):
    order = await create_order(session, {catalog["black"]: 1}, data())
    await workflow.confirm_payment(session, order.id, 111)
    mgr = FakeBot()
    await process_outbox(session, {"manager": mgr}, IDS)  # бота склада нет
    pending = (await session.scalars(select(Notification).where(Notification.status == "pending"))).all()
    assert {n.bot for n in pending} == {"warehouse"}


async def test_keyboards_by_status(session, catalog):
    order = await create_order(session, {catalog["black"]: 1}, data())
    assert buttons(keyboard(order, "manager", "pay_confirm")) == ["pay_yes", "back"]
    assert buttons(keyboard(order, "manager", "cancel_confirm")) == ["cancel_yes", "back"]
    assert keyboard(order, "warehouse") is None  # не оплачен — складу нечего делать
    o = await workflow.confirm_payment(session, order.id, 111)
    assert buttons(keyboard(o, "manager")) == ["ttn"]  # после оплаты отменить нельзя — только ТТН
    assert buttons(keyboard(o, "warehouse", "missing")) == ["miss_item", "back"]
    assert "Автоскасування" not in order_text(o, "manager")
