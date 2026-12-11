"""Модели БД.

Сайт пишет в те же таблицы, которыми позже будет пользоваться CRM:
каталог, остатки с резервом, клиенты, заказы, журнал действий.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

Money = Numeric(12, 2)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# ---------------------------------------------------------------- каталог


class Category(Base):
    __tablename__ = "category"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    slug: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    sort: Mapped[int] = mapped_column(Integer, default=100)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    products: Mapped[list[Product]] = relationship(back_populates="category")


class Brand(Base):
    __tablename__ = "brand"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    slug: Mapped[str] = mapped_column(String(120), unique=True)


class Product(TimestampMixin, Base):
    """Карточка: «PETG Sunlu». Цвет, диаметр и вес — в вариантах."""

    __tablename__ = "product"

    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("category.id"))
    brand_id: Mapped[int | None] = mapped_column(ForeignKey("brand.id"))
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(220), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    image: Mapped[str | None] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    category: Mapped[Category] = relationship(back_populates="products", lazy="joined")
    brand: Mapped[Brand | None] = relationship(lazy="joined")
    variants: Mapped[list[Variant]] = relationship(back_populates="product", order_by="Variant.id", lazy="selectin")


class Variant(TimestampMixin, Base):
    """Конкретный SKU: цвет + диаметр + вес катушки."""

    __tablename__ = "variant"
    __table_args__ = (
        CheckConstraint("price >= 0", name="price_nonneg"),
        CheckConstraint("price_wholesale IS NULL OR price_wholesale >= 0", name="wprice_nonneg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id"), index=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True)
    color_name: Mapped[str] = mapped_column(String(64), default="")
    color_hex: Mapped[str | None] = mapped_column(String(7))
    diameter_mm: Mapped[Decimal | None] = mapped_column(Numeric(4, 2))
    weight_g: Mapped[int | None] = mapped_column(Integer)
    price: Mapped[Decimal] = mapped_column(Money)
    price_wholesale: Mapped[Decimal | None] = mapped_column(Money)
    allow_preorder: Mapped[bool] = mapped_column(Boolean, default=False)
    image: Mapped[str | None] = mapped_column(String(300))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    product: Mapped[Product] = relationship(back_populates="variants", lazy="joined")
    stock: Mapped[Stock | None] = relationship(lazy="joined", uselist=False)

    @property
    def title(self) -> str:
        parts = [self.product.name]
        if self.color_name:
            parts.append(self.color_name)
        return " ".join(parts)

    @property
    def options_label(self) -> str:
        parts = []
        if self.diameter_mm is not None:
            parts.append(f"{self.diameter_mm.normalize():f} мм")
        if self.weight_g:
            parts.append(f"{self.weight_g / 1000:g} кг" if self.weight_g >= 1000 else f"{self.weight_g} г")
        return " · ".join(parts)


class Stock(Base):
    """Остаток единственного склада «Основний»."""

    __tablename__ = "stock"
    __table_args__ = (
        CheckConstraint("on_hand >= 0", name="on_hand_nonneg"),
        CheckConstraint("reserved >= 0", name="reserved_nonneg"),
        CheckConstraint("reserved <= on_hand", name="reserved_le_on_hand"),
    )

    variant_id: Mapped[int] = mapped_column(ForeignKey("variant.id", ondelete="CASCADE"), primary_key=True)
    on_hand: Mapped[int] = mapped_column(Integer, default=0)
    reserved: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    @property
    def available(self) -> int:
        return self.on_hand - self.reserved


class StockMovement(TimestampMixin, Base):
    """Журнал движений. Только вставка."""

    __tablename__ = "stock_movement"
    __table_args__ = (
        CheckConstraint(
            "type IN ('import','receipt','write_off','shipment','return','adjustment')",
            name="type_valid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    variant_id: Mapped[int] = mapped_column(ForeignKey("variant.id"), index=True)
    type: Mapped[str] = mapped_column(String(16))
    qty: Mapped[int] = mapped_column(Integer)
    on_hand_after: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text, default="")
    order_id: Mapped[int | None] = mapped_column(ForeignKey("order.id"))
    source: Mapped[str] = mapped_column(String(32), default="")
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff.id"))
    shipment_id: Mapped[int | None] = mapped_column(ForeignKey("shipment.id"))


class StockSubscription(TimestampMixin, Base):
    """«Повідомити про появу»."""

    __tablename__ = "stock_subscription"
    __table_args__ = (
        Index(
            "uq_stock_subscription_active",
            "variant_id",
            "contact",
            unique=True,
            postgresql_where=text("notified_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    variant_id: Mapped[int] = mapped_column(ForeignKey("variant.id", ondelete="CASCADE"))
    contact: Mapped[str] = mapped_column(String(120))
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- клиенты


class Customer(TimestampMixin, Base):
    """Контакт для CRM: создаётся/обновляется по телефону при каждом заказе.

    Аккаунтов на сайте нет: покупатель просто оформляет заказ.
    """

    __tablename__ = "customer"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(13), unique=True)
    first_name: Mapped[str] = mapped_column(String(64), default="")
    last_name: Mapped[str] = mapped_column(String(64), default="")
    # CRM: партнёры приводят клиентов и получают комиссию с отгруженного
    is_partner: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    commission_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"), server_default="0")
    note: Mapped[str] = mapped_column(Text, default="", server_default="")

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip() or self.phone


# ----------------------------------------------------------------- заказы

ORDER_STATUSES = {
    "created": "Створений",
    "confirmed": "Підтверджене (чекає сплату)",
    "paid": "Оплачене (готується до відправки)",
    "shipped": "Відправлене",
    "cancelled": "Скасоване",
}
# Пока заказ в этих статусах, его можно отменить (и он отменится сам через N дней).
CANCELLABLE_STATUSES = ("created", "confirmed")

DELIVERY_METHODS = {
    "np": "Нова Пошта",
    "pickup": "Самовивіз в Одесі",
    "ukrposhta": "Укрпошта",
}

PAYMENT_METHODS = {
    "cod": "Вже замовляли у нас — оплата при отриманні",
    "advance": "Перше замовлення — аванс, решта при отриманні",
    "full": "Повна оплата — переказ на рахунок",
}


class Order(TimestampMixin, Base):
    __tablename__ = "order"
    __table_args__ = (
        CheckConstraint("status IN ('created','confirmed','paid','shipped','cancelled')", name="status_valid"),
        CheckConstraint("delivery_method IN ('np','pickup','ukrposhta')", name="delivery_method_valid"),
        CheckConstraint(
            "payment_method IS NULL OR payment_method IN ('cod','advance','full')", name="payment_method_valid"
        ),
        Index("ix_order_status_auto_cancel", "status", "auto_cancel_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="created")
    customer_id: Mapped[int] = mapped_column(ForeignKey("customer.id"), index=True)

    recipient_first_name: Mapped[str] = mapped_column(String(64))
    recipient_last_name: Mapped[str] = mapped_column(String(64))
    recipient_phone: Mapped[str] = mapped_column(String(13))

    delivery_method: Mapped[str] = mapped_column(String(16))
    # Нова Пошта
    np_city_ref: Mapped[str | None] = mapped_column(String(36))
    np_warehouse_ref: Mapped[str | None] = mapped_column(String(36))
    np_verified: Mapped[bool] = mapped_column(Boolean, default=True)
    # Нова Пошта и Укрпошта: город и отделение/индекс текстом
    city_name: Mapped[str] = mapped_column(String(200), default="")
    branch_name: Mapped[str] = mapped_column(String(300), default="")

    payment_method: Mapped[str | None] = mapped_column(String(16))  # необязательно
    prepay_amount: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    items_total: Mapped[Decimal] = mapped_column(Money)
    has_backorder: Mapped[bool] = mapped_column(Boolean, default=False)
    comment: Mapped[str] = mapped_column(Text, default="")

    auto_cancel_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payment_confirmed_by: Mapped[int | None] = mapped_column(BigInteger)  # Telegram ID менеджера
    assembled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assembled_by: Mapped[int | None] = mapped_column(BigInteger)  # Telegram ID кладовщика
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str] = mapped_column(Text, default="")
    # CRM
    internal_note: Mapped[str] = mapped_column(Text, default="", server_default="")
    partner_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), index=True)
    partner_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"), server_default="0")
    # ТТН и файл наклейки: вносит менеджер после подтверждения оплаты, получает кладовщик
    ttn: Mapped[str] = mapped_column(String(32), default="", server_default="")
    label_path: Mapped[str | None] = mapped_column(String(300))  # имя файла в LABELS_DIR
    label_name: Mapped[str | None] = mapped_column(String(200))  # исходное имя файла
    ttn_added_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    items: Mapped[list[OrderItem]] = relationship(back_populates="order", order_by="OrderItem.id", lazy="selectin")
    # selectin, а не joined: FOR UPDATE несовместим с outer join
    customer: Mapped[Customer] = relationship(foreign_keys=[customer_id], lazy="selectin")
    partner: Mapped[Customer | None] = relationship(foreign_keys=[partner_id], lazy="selectin")

    @property
    def status_label(self) -> str:
        return ORDER_STATUSES.get(self.status, self.status)

    @property
    def delivery_label(self) -> str:
        return DELIVERY_METHODS.get(self.delivery_method, self.delivery_method)

    @property
    def payment_label(self) -> str:
        if not self.payment_method:
            return "Не обрано — уточнить менеджер"
        return PAYMENT_METHODS.get(self.payment_method, self.payment_method)

    @property
    def cod_amount(self) -> Decimal:
        """Сколько клиент платит при получении."""
        if self.payment_method == "cod":
            return self.items_total
        if self.payment_method == "advance":
            return max(self.items_total - self.prepay_amount, Decimal("0"))
        return Decimal("0")

    @property
    def full_name(self) -> str:
        return f"{self.recipient_first_name} {self.recipient_last_name}".strip()

    @property
    def can_cancel(self) -> bool:
        return self.status in CANCELLABLE_STATUSES


class OrderItem(Base):
    __tablename__ = "order_item"
    __table_args__ = (
        CheckConstraint("qty_ordered > 0", name="qty_ordered_pos"),
        CheckConstraint("qty_shipped >= 0", name="qty_shipped_nonneg"),
        CheckConstraint("qty_reserved >= 0", name="qty_reserved_nonneg"),
        CheckConstraint("qty_shipped <= qty_ordered", name="shipped_le_ordered"),
        CheckConstraint("qty_returned >= 0 AND qty_returned <= qty_shipped", name="returned_le_shipped"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True)
    variant_id: Mapped[int] = mapped_column(ForeignKey("variant.id"))
    sku: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(300))
    price: Mapped[Decimal] = mapped_column(Money)
    qty_ordered: Mapped[int] = mapped_column(Integer)
    qty_shipped: Mapped[int] = mapped_column(Integer, default=0)
    qty_reserved: Mapped[int] = mapped_column(Integer, default=0)
    missing_reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    qty_returned: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    order: Mapped[Order] = relationship(back_populates="items")

    @property
    def qty_remaining(self) -> int:
        """«Залишилось»."""
        return self.qty_ordered - self.qty_shipped

    @property
    def qty_returnable(self) -> int:
        return self.qty_shipped - self.qty_returned

    @property
    def line_total(self) -> Decimal:
        return self.price * self.qty_ordered


# ------------------------------------------------------ CRM: отгрузки, оплаты

SHIPMENT_KINDS = {"shipment": "Відвантаження", "return": "Повернення"}


class Shipment(TimestampMixin, Base):
    """Документ отгрузки (частичной или полной) либо возврата по заказу.

    Номер для людей: «S-001391/1». На этапе «Нова Пошта» сюда пишется ТТН.
    """

    __tablename__ = "shipment"
    __table_args__ = (
        CheckConstraint("kind IN ('shipment','return')", name="kind_valid"),
        Index("uq_shipment_order_seq", "order_id", "kind", "seq", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("order.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="shipment")
    seq: Mapped[int] = mapped_column(Integer)
    ttn: Mapped[str] = mapped_column(String(32), default="")
    comment: Mapped[str] = mapped_column(Text, default="")
    restock: Mapped[bool] = mapped_column(Boolean, default=True)  # для возврата: товар вернулся на склад
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff.id"))

    order: Mapped[Order] = relationship(lazy="joined")
    items: Mapped[list[ShipmentItem]] = relationship(
        back_populates="shipment", order_by="ShipmentItem.id", lazy="selectin"
    )
    staff: Mapped[Staff | None] = relationship(lazy="joined")

    @property
    def label(self) -> str:
        suffix = f"/{self.seq}" if self.kind == "shipment" else f"/П{self.seq}"
        return f"{self.order.number}{suffix}"

    @property
    def kind_label(self) -> str:
        return SHIPMENT_KINDS.get(self.kind, self.kind)

    @property
    def total(self) -> Decimal:
        return sum((i.line_total for i in self.items), Decimal("0"))


class ShipmentItem(Base):
    __tablename__ = "shipment_item"
    __table_args__ = (CheckConstraint("qty > 0", name="qty_pos"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    shipment_id: Mapped[int] = mapped_column(ForeignKey("shipment.id", ondelete="CASCADE"), index=True)
    order_item_id: Mapped[int] = mapped_column(ForeignKey("order_item.id"), index=True)
    qty: Mapped[int] = mapped_column(Integer)

    shipment: Mapped[Shipment] = relationship(back_populates="items")
    order_item: Mapped[OrderItem] = relationship(lazy="joined")

    @property
    def line_total(self) -> Decimal:
        return self.order_item.price * self.qty


PAYMENT_KINDS = {
    "payment": "Оплата / передоплата",
    "cod": "Накладений платіж отримано",
    "refund": "Повернення коштів клієнту",
    "payout": "Виплата комісії партнеру",
}
PAYMENT_CHANNELS = {"bank": "Рахунок ФОП", "card": "Картка", "cash": "Готівка", "np": "Нова Пошта (НП)"}


class Payment(TimestampMixin, Base):
    """Движение денег, внесённое сотрудником. Интеграции с банком/РРО нет."""

    __tablename__ = "payment"
    __table_args__ = (
        CheckConstraint("kind IN ('payment','cod','refund','payout')", name="kind_valid"),
        CheckConstraint("channel IN ('bank','card','cash','np')", name="channel_valid"),
        CheckConstraint("amount > 0", name="amount_pos"),
        CheckConstraint("order_id IS NOT NULL OR customer_id IS NOT NULL", name="has_owner"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("order.id"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customer.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    channel: Mapped[str] = mapped_column(String(16))
    amount: Mapped[Decimal] = mapped_column(Money)
    paid_on: Mapped[date] = mapped_column(Date, index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    staff_id: Mapped[int | None] = mapped_column(ForeignKey("staff.id"))

    order: Mapped[Order | None] = relationship(lazy="joined")
    customer: Mapped[Customer | None] = relationship(lazy="joined")
    staff: Mapped[Staff | None] = relationship(lazy="joined")

    @property
    def kind_label(self) -> str:
        return PAYMENT_KINDS.get(self.kind, self.kind)

    @property
    def channel_label(self) -> str:
        return PAYMENT_CHANNELS.get(self.channel, self.channel)

    @property
    def signed_amount(self) -> Decimal:
        """Для баланса клиента: приход «+», возврат «−»."""
        return -self.amount if self.kind == "refund" else self.amount


# ------------------------------------------------------------ сотрудники

STAFF_ROLES = {
    "owner": "Власник",
    "manager": "Менеджер",
    "warehouse": "Комірник",
    "accountant": "Бухгалтер",
}


class Staff(TimestampMixin, Base):
    """Сотрудник с доступом в CRM."""

    __tablename__ = "staff"
    __table_args__ = (CheckConstraint("role IN ('owner','manager','warehouse','accountant')", name="role_valid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Меняется при смене пароля/блокировке — старые сессии становятся недействительными.
    session_version: Mapped[int] = mapped_column(Integer, default=1)

    @property
    def role_label(self) -> str:
        return STAFF_ROLES.get(self.role, self.role)


# ---------------------------------------------------------------- Telegram


class Notification(TimestampMixin, Base):
    """Очередь сообщений в Telegram (outbox).

    Сайт и бизнес-логика только кладут сюда задачи, а процесс ботов
    отправляет их с повторами. Заказ не теряется, если Telegram недоступен.
    kind:
      order_card — карточка заказа всем сотрудникам бота (payload.header)
      refresh    — обновить уже отправленные карточки заказа
      text       — произвольный текст (payload.text)
    """

    __tablename__ = "notification"
    __table_args__ = (
        CheckConstraint("bot IN ('manager','warehouse')", name="bot_valid"),
        CheckConstraint("status IN ('pending','sent','failed')", name="status_valid"),
        Index("ix_notification_pending", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    bot: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"))
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_error: Mapped[str] = mapped_column(Text, default="")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TgMessage(Base):
    """Отправленные карточки заказа — чтобы обновлять их у всех сотрудников."""

    __tablename__ = "tg_message"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    bot: Mapped[str] = mapped_column(String(16))
    order_id: Mapped[int] = mapped_column(ForeignKey("order.id", ondelete="CASCADE"), index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    header: Mapped[str] = mapped_column(String(200), default="")


# -------------------------------------------------------------- служебные


class AuditLog(TimestampMixin, Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # customer — id клиента; staff — Telegram ID (боты); user — staff.id (CRM); system; api
    actor_type: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(32))
    entity_id: Mapped[int | None] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(JSONB, default=dict)
    source: Mapped[str] = mapped_column(String(32), default="site")
    ip: Mapped[str | None] = mapped_column(String(45))


class NpCache(Base):
    __tablename__ = "np_cache"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[list] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ImportBatch(TimestampMixin, Base):
    __tablename__ = "import_batch"

    id: Mapped[int] = mapped_column(primary_key=True)
    file_name: Mapped[str] = mapped_column(String(300))
    file_sha256: Mapped[str] = mapped_column(String(64))
    dry_run: Mapped[bool] = mapped_column(Boolean)
    rows_total: Mapped[int] = mapped_column(Integer)
    rows_ok: Mapped[int] = mapped_column(Integer)
    errors: Mapped[list] = mapped_column(JSONB, default=list)
