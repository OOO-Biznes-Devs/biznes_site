from dataclasses import dataclass

from app.models import Variant

IN_STOCK = "in_stock"
PREORDER = "preorder"
OUT = "out"

LABELS = {IN_STOCK: "В наявності", PREORDER: "Під замовлення", OUT: "Немає"}
SCHEMA_ORG = {
    IN_STOCK: "https://schema.org/InStock",
    PREORDER: "https://schema.org/PreOrder",
    OUT: "https://schema.org/OutOfStock",
}


@dataclass(frozen=True)
class Availability:
    status: str
    available: int

    @property
    def label(self) -> str:
        if self.status == IN_STOCK:
            return f"В наявності: {self.available} шт"
        return LABELS[self.status]

    @property
    def schema_org(self) -> str:
        return SCHEMA_ORG[self.status]

    @property
    def can_buy(self) -> bool:
        return self.status != OUT

    def max_qty(self, limit: int) -> int:
        """Сколько можно положить в корзину."""
        if self.status == PREORDER:
            return limit
        return min(self.available, limit)


def availability(variant: Variant) -> Availability:
    available = max(variant.stock.available, 0) if variant.stock else 0
    if available > 0:
        return Availability(IN_STOCK, available)
    if variant.allow_preorder:
        return Availability(PREORDER, 0)
    return Availability(OUT, 0)
