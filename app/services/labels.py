"""ТТН и наклейка: менеджер вносит после подтверждения оплаты, кладовщик получает в бот
файл наклейки и список «що пакувати».

Файлы лежат в LABELS_DIR (не публичная папка), отдаются только сотрудникам CRM и боту.
"""

from __future__ import annotations

import os
import secrets
from datetime import UTC, datetime
from html import escape
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Order
from app.services.audit import audit
from app.services.notify import enqueue
from app.services.workflow import Actor, WorkflowError, as_actor, lock_order

# Сигнатуры допустимых файлов → расширение
_MAGIC = ((b"%PDF-", "pdf"), (b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"))
CONTENT_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg"}


class LabelError(WorkflowError):
    pass


def labels_dir() -> Path:
    return Path(get_settings().labels_dir)


def normalize_ttn(raw: str) -> str:
    """«20 4500 1234 5678» → «20450012345678». Пустая строка — без ТТН."""
    if any(c.isalpha() for c in raw):
        raise LabelError("ТТН — лише цифри")
    ttn = "".join(c for c in raw if c.isdigit())
    if raw.strip() and not 10 <= len(ttn) <= 20:
        raise LabelError("ТТН має містити 10–20 цифр")
    return ttn


def file_kind(body: bytes) -> str:
    for magic, ext in _MAGIC:
        if body.startswith(magic):
            return ext
    raise LabelError("Наліпка має бути PDF, PNG або JPG")


def label_file(order: Order) -> Path | None:
    if not order.label_path:
        return None
    path = labels_dir() / Path(order.label_path).name  # имя из БД, без каталогов
    return path if path.is_file() else None


def download_name(order: Order) -> str:
    ext = Path(order.label_path or "").suffix or ".pdf"
    return f"ttn-{order.number}{ext}"


def packing_text(order: Order, updated: bool = False) -> str:
    """Подпись для кладовщика (HTML, без цен)."""
    head = "🔄 Оновлено: наліпка" if updated else "🏷 Наліпка"
    ttn = f" · ТТН {order.ttn}" if order.ttn else ""
    lines = [f"<b>{head} {escape(order.number)}{ttn}</b>"]
    where = ", ".join(x for x in (order.city_name, order.branch_name) if x)
    lines.append(f"👤 {escape(order.full_name)} · {escape(order.recipient_phone)}")
    lines.append(f"🚚 {escape(order.delivery_label)}{': ' + escape(where) if where else ''}")
    lines.append("")
    lines.append("<b>Що пакувати:</b>")
    total = 0
    for item in order.items:
        if item.qty_remaining <= 0:
            continue
        total += item.qty_remaining
        lines.append(f"• <code>{escape(item.sku)}</code> {escape(item.title)} — <b>{item.qty_remaining} шт</b>")
    lines.append(f"Всього: {total} шт")
    if any(i.qty_shipped for i in order.items):
        lines.append("ℹ️ Частину вже відвантажено — у списку лише залишок.")
    return "\n".join(lines)


def _write(body: bytes, number: str, ext: str) -> str:
    directory = labels_dir()
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{number}-{secrets.token_hex(6)}.{ext}"
    tmp = directory / f".{name}.tmp"
    tmp.write_bytes(body)
    os.replace(tmp, directory / name)
    return name


def _remove(name: str | None) -> None:
    if name:
        (labels_dir() / Path(name).name).unlink(missing_ok=True)


async def set_label(
    session: AsyncSession,
    order_id: int,
    ttn_raw: str,
    actor: Actor | int,
    *,
    body: bytes | None = None,
    file_name: str = "",
) -> Order:
    """Записать ТТН и/или файл наклейки и отправить кладовщику.

    Только для оплаченного заказа: до подтверждения оплаты ТТН не создаётся.
    Пустые поля не стирают уже внесённое.
    """
    who = as_actor(actor, "bot_manager")
    ttn = normalize_ttn(ttn_raw)
    ext = None
    if body is not None:
        if len(body) > get_settings().label_max_bytes:
            raise LabelError("Файл завеликий (до 5 МБ)")
        ext = file_kind(body)
    if not ttn and body is None:
        raise LabelError("Вкажіть ТТН або додайте файл наліпки")

    new_file: str | None = None
    old_file: str | None = None
    try:
        order = await lock_order(session, order_id)
        if order.status != "paid":
            if order.status in ("created", "confirmed"):
                raise LabelError("ТТН додається лише після підтвердження оплати")
            raise LabelError(f"Замовлення вже «{order.status_label}»")
        updated = bool(order.ttn or order.label_path)
        if ttn:
            order.ttn = ttn
        if body is not None and ext is not None:
            new_file = _write(body, order.number, ext)
            old_file, order.label_path = order.label_path, new_file
            order.label_name = (file_name or f"ttn.{ext}")[-200:]
        order.ttn_added_at = datetime.now(UTC)
        audit(
            session,
            action="order.label_set",
            entity="order",
            entity_id=order.id,
            actor_type=who.type,
            actor_id=who.id,
            source=who.source,
            data={"ttn": order.ttn, "file": order.label_name if body is not None else None, "updated": updated},
        )
        enqueue(session, "warehouse", "label", order.id, updated=updated)
        enqueue(session, "manager", "refresh", order.id)
        enqueue(session, "warehouse", "refresh", order.id)
        await session.commit()
    except Exception:
        await session.rollback()
        _remove(new_file)  # файл без записи в БД не оставляем
        raise
    _remove(old_file)
    return order
