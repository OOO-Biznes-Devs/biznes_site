"""Аккаунты покупателей: телефон + пароль или Telegram Login Widget."""

import hashlib
import hmac
import secrets
import time

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import Account

SESSION_ACCOUNT = "account_id"
SESSION_CSRF = "csrf"
TELEGRAM_AUTH_MAX_AGE_S = 24 * 3600

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_hex, digest_hex = stored.split("$", 2)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **_SCRYPT)
    return hmac.compare_digest(digest.hex(), digest_hex)


def validate_password(password: str) -> str | None:
    if len(password) < 8:
        return "Пароль має містити щонайменше 8 символів"
    if len(password) > 128:
        return "Пароль занадто довгий"
    return None


def verify_telegram_auth(data: dict[str, str], bot_token: str, now: float | None = None) -> dict[str, str]:
    """Проверка данных Telegram Login Widget.

    https://core.telegram.org/widgets/login#checking-authorization
    Возвращает поля без `hash` или бросает ValueError.
    """
    data = dict(data)
    received = data.pop("hash", "")
    if not received or "id" not in data or "auth_date" not in data:
        raise ValueError("Неповні дані Telegram")
    check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hashlib.sha256(bot_token.encode()).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise ValueError("Невірний підпис Telegram")
    now = time.time() if now is None else now
    try:
        auth_date = int(data["auth_date"])
    except ValueError as exc:
        raise ValueError("Невірна дата авторизації") from exc
    if now - auth_date > TELEGRAM_AUTH_MAX_AGE_S:
        raise ValueError("Посилання для входу застаріло, спробуйте ще раз")
    return data


def login(request: Request, account: Account) -> None:
    # Новый CSRF-токен при смене пользователя; корзина сохраняется.
    request.session[SESSION_ACCOUNT] = account.id
    request.session[SESSION_CSRF] = secrets.token_urlsafe(32)


def logout(request: Request) -> None:
    request.session.pop(SESSION_ACCOUNT, None)
    request.session[SESSION_CSRF] = secrets.token_urlsafe(32)


async def current_account(request: Request, session: AsyncSession = Depends(get_session)) -> Account | None:
    account_id = request.session.get(SESSION_ACCOUNT)
    if not account_id:
        return None
    account = await session.get(Account, int(account_id))
    if account is None or not account.is_active:
        request.session.pop(SESSION_ACCOUNT, None)
        return None
    return account


async def require_account(account: Account | None = Depends(current_account)) -> Account:
    if account is None:
        raise HTTPException(status_code=303, headers={"Location": "/account/login"})
    return account


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF)
    if not token:
        token = request.session[SESSION_CSRF] = secrets.token_urlsafe(32)
    return token


def check_csrf(request: Request, token: str | None) -> None:
    expected = request.session.get(SESSION_CSRF)
    if not expected or not token or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=403, detail="Сторінка застаріла, оновіть її та спробуйте ще раз")


def telegram_enabled() -> bool:
    return get_settings().telegram_login_enabled
