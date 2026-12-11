"""CSRF-защита форм (аккаунтов на сайте нет)."""

import hmac
import secrets

from fastapi import HTTPException, Request

SESSION_CSRF = "csrf"


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF)
    if not token:
        token = request.session[SESSION_CSRF] = secrets.token_urlsafe(32)
    return str(token)


def check_csrf(request: Request, token: object) -> None:
    expected = request.session.get(SESSION_CSRF)
    if not expected or not isinstance(token, str) or not hmac.compare_digest(expected, token):
        raise HTTPException(status_code=403, detail="Сторінка застаріла, оновіть її та спробуйте ще раз")
