"""Модели БД.

Сайт пишет в те же таблицы, которыми позже будет пользоваться CRM:
каталог, остатки с резервом, клиенты, заказы, журнал действий.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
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

    items: Mapped[list[OrderItem]] = relationship(back_populates="order", order_by="OrderItem.id", lazy="selectin")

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

    order: Mapped[Order] = relationship(back_populates="items")

    @property
    def qty_remaining(self) -> int:
        """«Залишилось»."""
        return self.qty_ordered - self.qty_shipped

    @property
    def line_total(self) -> Decimal:
        return self.price * self.qty_ordered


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

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor_type: Mapped[str] = mapped_column(String(16))  # customer / staff / system
    actor_id: Mapped[int | None] = mapped_column(BigInteger)  # для staff — Telegram ID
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
