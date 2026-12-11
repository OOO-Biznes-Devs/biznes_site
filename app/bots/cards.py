"""Тексты карточек заказа и inline-кнопки для обоих ботов."""

from __future__ import annotations

from datetime import datetime
from html import escape
from typing import Literal
from zoneinfo import ZoneInfo

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import get_settings
from app.models import Order
from app.services.utils import fmt_money

KYIV = ZoneInfo("Europe/Kyiv")
BotName = Literal["manager", "warehouse"]


class OrderCb(CallbackData, prefix="o"):
    action: str
    order_id: int
    item_id: int = 0


def _dt(value: datetime) -> str:
    return value.astimezone(KYIV).strftime("%d.%m.%Y %H:%M")


def delivery_line(order: Order) -> str:
    if order.delivery_method == "pickup":
        s = get_settings()
        return f"🏬 Самовивіз в Одесі ({escape(s.pickup_address)})"
    where = ", ".join(x for x in (order.city_name, order.branch_name) if x)
    line = f"🚚 {escape(order.delivery_label)}: {escape(where)}"
    if order.delivery_method == "np" and not order.np_verified:
        line += "\n   ⚠️ адресу не перевірено в НП (API не відповідав)"
    return line


def payment_line(order: Order) -> str:
    if order.payment_method == "advance":
        return (
            f"💳 Перше замовлення: аванс {fmt_money(order.prepay_amount)} грн, "
            f"решта {fmt_money(order.cod_amount)} грн при отриманні"
        )
    if order.payment_method == "cod":
        return f"💳 Вже замовляли: оплата {fmt_money(order.cod_amount)} грн при отриманні"
    if order.payment_method == "full":
        return f"💳 Повна оплата на рахунок: {fmt_money(order.items_total)} грн"
    return "💳 Спосіб оплати не обрано — уточніть у клієнта"


def order_text(order: Order, bot: BotName, header: str = "") -> str:
    lines: list[str] = []
    if header:
        lines.append(f"<b>{escape(header)}</b>")
    lines.append(f"<b>{escape(order.number)}</b> · {fmt_money(order.items_total)} грн")
    lines.append(f"Статус: {escape(order.status_label)}")
    lines.append(f"👤 {escape(order.full_name)} · {escape(order.recipient_phone)}")
    lines.append(delivery_line(order))
    if bot == "manager":
        lines.append(payment_line(order))
    if order.comment:
        lines.append(f"💬 {escape(order.comment)}")

    lines.append("")
    lines.append("<b>Склад замовлення:</b>")
    for item in order.items:
        line = f"• {escape(item.title)} — {item.qty_ordered} шт"
        if bot == "manager":
            line += f" × {fmt_money(item.price)} = {fmt_money(item.line_total)} грн"
        if item.qty_reserved < item.qty_ordered and order.status != "cancelled":
            line += f" (під замовлення: {item.qty_ordered - item.qty_reserved} шт)"
        if item.missing_reported_at:
            line += " — ⚠️ <b>немає на складі</b>"
        lines.append(line)
    if bot == "manager":
        lines.append(f"<b>Сума: {fmt_money(order.items_total)} грн</b>")

    lines.append("")
    if order.status in ("created", "confirmed"):
        lines.append(f"⏳ Автоскасування {_dt(order.auto_cancel_at)}, якщо оплату не підтверджено")
    if order.payment_confirmed_at:
        lines.append(f"✅ Оплату підтверджено {_dt(order.payment_confirmed_at)}")
    if order.ttn or order.label_path:
        lines.append(f"🏷 ТТН {escape(order.ttn) or '—'}" + (" · наліпка є" if order.label_path else " · наліпки немає"))
    if order.assembled_at:
        lines.append(f"📦 Зібрано {_dt(order.assembled_at)}")
    if order.status == "cancelled" and order.cancelled_at:
        lines.append(f"❌ Скасовано {_dt(order.cancelled_at)}: {escape(order.cancel_reason)}")
    return "\n".join(lines).rstrip()


def _btn(text: str, action: str, order: Order, item_id: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text, callback_data=OrderCb(action=action, order_id=order.id, item_id=item_id).pack()
    )


def manager_keyboard(order: Order, mode: str = "default") -> InlineKeyboardMarkup | None:
    if mode == "pay_confirm":
        rows = [[_btn("Так, оплату отримано", "pay_yes", order), _btn("← Назад", "back", order)]]
    elif mode == "cancel_confirm":
        rows = [[_btn("Так, скасувати", "cancel_yes", order), _btn("← Назад", "back", order)]]
    elif order.status == "created":
        rows = [
            [_btn("✅ Підтвердити", "confirm", order), _btn("💳 Оплату отримано", "pay", order)],
            [_btn("❌ Скасувати", "cancel", order)],
        ]
    elif order.status == "confirmed":
        rows = [[_btn("💳 Оплату отримано", "pay", order)], [_btn("❌ Скасувати", "cancel", order)]]
    elif order.status == "paid":
        label = "🏷 Замінити ТТН / наліпку" if order.ttn or order.label_path else "🏷 Додати ТТН і наліпку"
        rows = [[_btn(label, "ttn", order)]]
    else:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


def warehouse_keyboard(order: Order, mode: str = "default") -> InlineKeyboardMarkup | None:
    if order.status != "paid" or order.assembled_at is not None:
        return None
    if mode == "missing":
        rows = [
            [_btn(f"⚠️ {item.title[:40]} ({item.qty_ordered} шт)", "miss_item", order, item.id)] for item in order.items
        ]
        rows.append([_btn("← Назад", "back", order)])
    else:
        rows = [[_btn("📦 Зібрано", "done", order), _btn("⚠️ Немає в наявності", "missing", order)]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def keyboard(order: Order, bot: BotName, mode: str = "default") -> InlineKeyboardMarkup | None:
    return manager_keyboard(order, mode) if bot == "manager" else warehouse_keyboard(order, mode)


def short_line(order: Order) -> str:
    extra = " · 📦 зібрано" if order.assembled_at else ""
    return f"{order.number} · {fmt_money(order.items_total)} грн · {order.status_label} · {order.full_name}{extra}"
