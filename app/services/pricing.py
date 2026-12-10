"""Цены: розница, опт и скидочные уровни.

- Опт (`account.price_type == "wholesale"`) берёт `variant.price_wholesale`, если она задана.
- Скидочный уровень даёт процент от розничной цены.
- Скидки не суммируются: клиент получает минимальную из доступных цен.
- Без входа в аккаунт — всегда розница.
"""

from decimal import Decimal

from app.models import Account, Variant
from app.services.utils import money


def unit_price(variant: Variant, account: Account | None) -> Decimal:
    price = money(variant.price)
    if account is None:
        return price
    candidates = [price]
    if account.price_type == "wholesale" and variant.price_wholesale is not None:
        candidates.append(money(variant.price_wholesale))
    tier = account.discount_tier
    if tier is not None and tier.percent > 0:
        candidates.append(money(variant.price * (Decimal(100) - tier.percent) / Decimal(100)))
    return min(candidates)
