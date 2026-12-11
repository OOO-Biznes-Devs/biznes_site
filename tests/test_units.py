from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.availability import IN_STOCK, OUT, PREORDER, availability
from app.services.utils import InvalidPhone, fmt_uah, normalize_phone, slugify


@pytest.mark.parametrize("raw", ["0671234567", "+380 67 123 45 67", "380671234567", "(067) 123-45-67", "671234567"])
def test_phone_normalization(raw):
    assert normalize_phone(raw) == "+380671234567"


@pytest.mark.parametrize("raw", ["", "123", "+7 999 123 45 67", "06712345678"])
def test_phone_invalid(raw):
    with pytest.raises(InvalidPhone):
        normalize_phone(raw)


def test_slugify_ukrainian():
    assert slugify("Сопло латунне 0.4 мм") == "soplo-latunne-0-4-mm"
    assert slugify("Аксесуари") == "aksesuary"


def _variant(price="646.00", on_hand=0, reserved=0, preorder=False):
    return SimpleNamespace(
        price=Decimal(price),
        allow_preorder=preorder,
        stock=SimpleNamespace(available=on_hand - reserved),
    )


def test_availability_statuses():
    a = availability(_variant(on_hand=3, reserved=2))
    assert (a.status, a.available, a.label) == (IN_STOCK, 1, "В наявності: 1 шт")
    assert availability(_variant(on_hand=2, reserved=2, preorder=True)).status == PREORDER
    out = availability(_variant(on_hand=2, reserved=2))
    assert out.status == OUT and not out.can_buy


def test_fmt_uah():
    assert fmt_uah(Decimal("1119")) == "1\u00a0119\u00a0₴"
    assert fmt_uah(Decimal("646.5")) == "646.50\u00a0₴"
