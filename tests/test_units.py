import hashlib
import hmac
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.auth import hash_password, verify_password, verify_telegram_auth
from app.services.availability import IN_STOCK, OUT, PREORDER, availability
from app.services.pricing import unit_price
from app.services.utils import InvalidPhone, normalize_phone, slugify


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


def _variant(price="646.00", wholesale=None, on_hand=0, reserved=0, preorder=False):
    return SimpleNamespace(
        price=Decimal(price),
        price_wholesale=Decimal(wholesale) if wholesale else None,
        allow_preorder=preorder,
        stock=SimpleNamespace(available=on_hand - reserved),
    )


def _account(price_type="retail", percent=None):
    tier = SimpleNamespace(percent=Decimal(percent)) if percent is not None else None
    return SimpleNamespace(price_type=price_type, discount_tier=tier)


def test_price_guest_is_retail():
    assert unit_price(_variant(wholesale="590"), None) == Decimal("646.00")


def test_price_wholesale_account():
    assert unit_price(_variant(wholesale="590"), _account("wholesale")) == Decimal("590.00")
    # опт без оптовой цены — розница
    assert unit_price(_variant(), _account("wholesale")) == Decimal("646.00")


def test_price_tier_and_no_stacking():
    assert unit_price(_variant(), _account(percent="5")) == Decimal("613.70")
    # опт 590 выгоднее −5% (613.70): берётся минимальная, скидки не суммируются
    assert unit_price(_variant(wholesale="590"), _account("wholesale", "5")) == Decimal("590.00")
    assert unit_price(_variant(wholesale="640"), _account("wholesale", "10")) == Decimal("581.40")


def test_availability_statuses():
    a = availability(_variant(on_hand=3, reserved=2))
    assert (a.status, a.available, a.label) == (IN_STOCK, 1, "В наявності: 1 шт")
    assert availability(_variant(on_hand=2, reserved=2, preorder=True)).status == PREORDER
    out = availability(_variant(on_hand=2, reserved=2))
    assert out.status == OUT and not out.can_buy


def test_password_hash():
    h = hash_password("секретний-пароль")
    assert verify_password("секретний-пароль", h)
    assert not verify_password("інший", h)
    assert not verify_password("x", None)


def _tg_sign(data: dict, token: str) -> dict:
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    sig = hmac.new(hashlib.sha256(token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest()
    return data | {"hash": sig}


def test_telegram_auth_valid_and_tampered():
    data = _tg_sign({"id": "42", "first_name": "Ivan", "auth_date": "1000"}, "T")
    assert verify_telegram_auth(data, "T", now=1100)["id"] == "42"
    with pytest.raises(ValueError):
        verify_telegram_auth(data | {"id": "43"}, "T", now=1100)
    with pytest.raises(ValueError):
        verify_telegram_auth(data, "other-token", now=1100)


def test_telegram_auth_expired():
    data = _tg_sign({"id": "42", "auth_date": "1000"}, "T")
    with pytest.raises(ValueError, match="застаріло"):
        verify_telegram_auth(data, "T", now=1000 + 2 * 24 * 3600)
