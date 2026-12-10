"""Сотрудники CRM: пароли, роли и права."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import STAFF_ROLES, Staff

# Права → роли. Владелец может всё.
PERMS: dict[str, tuple[str, ...]] = {
    "orders.view": ("owner", "manager", "warehouse", "accountant"),
    "orders.edit": ("owner", "manager"),  # подтверждение, оплата, отмена, правка позиций
    "orders.ship": ("owner", "manager", "warehouse"),  # отгрузки и возвраты товара
    "stock.view": ("owner", "manager", "warehouse", "accountant"),
    "stock.edit": ("owner", "warehouse"),  # приход, списание, инвентаризация, импорт
    "products.view": ("owner", "manager", "warehouse", "accountant"),
    "products.edit": ("owner", "manager"),
    "customers.view": ("owner", "manager", "accountant"),
    "customers.edit": ("owner", "manager"),
    "finance.view": ("owner", "manager", "accountant"),
    "finance.edit": ("owner", "manager", "accountant"),
    "finance.delete": ("owner", "accountant"),
    "audit.view": ("owner",),
    "staff.edit": ("owner",),
}

MIN_PASSWORD = 10
_N, _R, _P = 2**14, 8, 1


class StaffError(Exception):
    pass


def can(role: str, perm: str) -> bool:
    return role == "owner" or role in PERMS.get(perm, ())


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = base64.b64encode
    return f"scrypt${_N}${_R}${_P}${b64(salt).decode()}${b64(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(dk)
        got = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


# Хэш-приманка: при неизвестном логине тратим то же время, что и при проверке пароля.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def check_password_policy(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise StaffError(f"Пароль має містити щонайменше {MIN_PASSWORD} символів")


async def authenticate(session: AsyncSession, login: str, password: str) -> Staff | None:
    staff = await session.scalar(select(Staff).where(func.lower(Staff.login) == login.strip().lower()))
    if staff is None:
        verify_password(password, _DUMMY_HASH)
        return None
    if not verify_password(password, staff.password_hash) or not staff.is_active:
        return None
    return staff


async def create_staff(
    session: AsyncSession, *, login: str, name: str, role: str, password: str, telegram_id: int | None = None
) -> Staff:
    login = login.strip().lower()
    if not login or not login.replace(".", "").replace("_", "").replace("-", "").isalnum():
        raise StaffError("Логін: латиниця, цифри, крапка, дефіс або підкреслення")
    if role not in STAFF_ROLES:
        raise StaffError("Невідома роль")
    check_password_policy(password)
    if await session.scalar(select(Staff.id).where(func.lower(Staff.login) == login)):
        raise StaffError("Такий логін уже існує")
    if telegram_id and await session.scalar(select(Staff.id).where(Staff.telegram_id == telegram_id)):
        raise StaffError("Цей Telegram ID уже прив'язаний до іншого співробітника")
    staff = Staff(
        login=login,
        name=name.strip() or login,
        role=role,
        password_hash=hash_password(password),
        is_active=True,
        telegram_id=telegram_id,
        session_version=1,
    )
    session.add(staff)
    await session.flush()
    return staff


def set_password(staff: Staff, password: str) -> None:
    check_password_policy(password)
    staff.password_hash = hash_password(password)
    staff.session_version += 1  # выкидывает старые сессии
