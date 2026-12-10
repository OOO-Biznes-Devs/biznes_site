"""Корзина хранится в подписанной cookie-сессии: {variant_id: qty}."""

from dataclasses import dataclass, field
from decimal import Decimal

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Account, Variant
from app.services.availability import Availability, availability
from app.services.pricing import unit_price

SESSION_KEY = "cart"


def read_cart(request: Request) -> dict[int, int]:
    raw = request.session.get(SESSION_KEY) or {}
    cart: dict[int, int] = {}
    for k, v in raw.items():
        try:
            vid, qty = int(k), int(v)
        except (TypeError, ValueError):
            continue
        if qty > 0:
            cart[vid] = qty
    return cart


def write_cart(request: Request, cart: dict[int, int]) -> None:
    request.session[SESSION_KEY] = {str(k): v for k, v in cart.items() if v > 0}


def cart_count(request: Request) -> int:
    return sum(read_cart(request).values())


@dataclass
class CartLine:
    variant: Variant
    qty: int
    price: Decimal
    retail_price: Decimal
    avail: Availability

    @property
    def total(self) -> Decimal:
        return self.price * self.qty

    @property
    def backorder_qty(self) -> int:
        """Сколько штук сверх свободного остатка (только для «під замовлення»)."""
        return max(self.qty - self.avail.available, 0)


@dataclass
class CartView:
    lines: list[CartLine] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((line.total for line in self.lines), Decimal("0.00"))

    @property
    def retail_total(self) -> Decimal:
        return sum((line.retail_price * line.qty for line in self.lines), Decimal("0.00"))

    @property
    def count(self) -> int:
        return sum(line.qty for line in self.lines)

    @property
    def has_backorder(self) -> bool:
        return any(line.backorder_qty for line in self.lines)


async def load_cart(session: AsyncSession, request: Request, account: Account | None, *, fix: bool = True) -> CartView:
    """Собирает корзину с актуальными ценами и остатками.

    Если товар исчез или остаток уменьшился, количество поправляется
    (fix=True) и пользователь видит сообщение.
    """
    limit = get_settings().max_line_qty
    cart = read_cart(request)
    view = CartView()
    if not cart:
        return view
    rows = (
        (await session.scalars(select(Variant).where(Variant.id.in_(cart.keys())).order_by(Variant.id))).unique().all()
    )
    by_id = {v.id: v for v in rows}
    changed = False
    for vid, qty in cart.items():
        variant = by_id.get(vid)
        if variant is None or not variant.is_active or not variant.product.is_active:
            view.messages.append("Один із товарів більше не продається і був прибраний з кошика.")
            cart[vid] = 0
            changed = True
            continue
        avail = availability(variant)
        max_qty = avail.max_qty(limit)
        if max_qty <= 0:
            view.messages.append(f"«{variant.title}» закінчився і був прибраний з кошика.")
            cart[vid] = 0
            changed = True
            continue
        if qty > max_qty:
            view.messages.append(f"«{variant.title}»: доступно лише {max_qty} шт, кількість змінено.")
            qty = cart[vid] = max_qty
            changed = True
        view.lines.append(
            CartLine(
                variant=variant,
                qty=qty,
                price=unit_price(variant, account),
                retail_price=unit_price(variant, None),
                avail=avail,
            )
        )
    if changed and fix:
        write_cart(request, cart)
    return view
