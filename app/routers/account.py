"""Регистрация и вход покупателей."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import Account, Order
from app.services import auth
from app.services.audit import audit
from app.services.auth import check_csrf, current_account, require_account
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash, render

router = APIRouter(prefix="/account")
tg_router = APIRouter()


@router.get("/login")
async def login_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    if account:
        return RedirectResponse("/account", status_code=303)
    return await render(request, "account/login.html", session, account, form={}, error=None, noindex=True)


@router.post("/login")
async def login_submit(
    request: Request,
    phone: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    check_csrf(request, csrf_token)
    account = None
    try:
        account = await session.scalar(select(Account).where(Account.phone == normalize_phone(phone)))
    except InvalidPhone:
        pass
    if account is None or not account.is_active or not auth.verify_password(password, account.password_hash):
        audit(
            session,
            action="account.login_failed",
            entity="account",
            entity_id=account.id if account else None,
            request=request,
        )
        await session.commit()
        return await render(
            request,
            "account/login.html",
            session,
            None,
            status_code=401,
            form={"phone": phone},
            error="Невірний телефон або пароль",
            noindex=True,
        )
    account.last_login_at = datetime.now(UTC)
    audit(
        session,
        action="account.login",
        entity="account",
        entity_id=account.id,
        actor_type="account",
        actor_id=account.id,
        request=request,
    )
    await session.commit()
    auth.login(request, account)
    return RedirectResponse("/account", status_code=303)


@router.get("/register")
async def register_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    if account:
        return RedirectResponse("/account", status_code=303)
    return await render(request, "account/register.html", session, account, form={}, errors={}, noindex=True)


@router.post("/register")
async def register_submit(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    data = await request.form()
    check_csrf(request, data.get("csrf_token"))
    form = {k: str(data.get(k, "")).strip() for k in ("first_name", "last_name", "phone", "email", "agree")}
    password = str(data.get("password", ""))
    errors: dict[str, str] = {}
    phone = ""
    try:
        phone = normalize_phone(form["phone"])
    except InvalidPhone as exc:
        errors["phone"] = str(exc)
    if not form["first_name"]:
        errors["first_name"] = "Вкажіть ім'я"
    if err := auth.validate_password(password):
        errors["password"] = err
    if password != str(data.get("password2", "")):
        errors["password2"] = "Паролі не збігаються"
    if form["agree"] != "1":
        errors["agree"] = "Потрібна згода на обробку персональних даних"
    if phone and await session.scalar(select(Account.id).where(Account.phone == phone)):
        errors["phone"] = "Цей номер уже зареєстровано. Увійдіть або зверніться до менеджера."
    if errors:
        return await render(
            request, "account/register.html", session, None, status_code=422, form=form, errors=errors, noindex=True
        )
    account = Account(
        phone=phone,
        password_hash=auth.hash_password(password),
        first_name=form["first_name"][:64],
        last_name=form["last_name"][:64],
        email=form["email"].lower()[:200] or None,
        last_login_at=datetime.now(UTC),
    )
    session.add(account)
    await session.flush()
    audit(
        session,
        action="account.registered",
        entity="account",
        entity_id=account.id,
        actor_type="account",
        actor_id=account.id,
        data={"via": "phone"},
        request=request,
    )
    await session.commit()
    auth.login(request, account)
    flash(request, "Обліковий запис створено", "ok")
    return RedirectResponse("/account", status_code=303)


@router.post("/logout")
async def logout(request: Request, csrf_token: str = Form("")):
    check_csrf(request, csrf_token)
    auth.logout(request)
    return RedirectResponse("/", status_code=303)


@router.get("")
async def account_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account = Depends(require_account),
):
    orders = (
        await session.scalars(select(Order).where(Order.account_id == account.id).order_by(Order.id.desc()).limit(50))
    ).all()
    return await render(request, "account/index.html", session, account, orders=orders, noindex=True)


@tg_router.get("/auth/telegram")
async def telegram_callback(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    """Callback Telegram Login Widget (data-auth-url)."""
    settings = get_settings()
    if not settings.telegram_login_enabled:
        return RedirectResponse("/account/login", status_code=303)
    try:
        data = auth.verify_telegram_auth(dict(request.query_params), settings.telegram_login_bot_token)
        tg_id = int(data["id"])
    except (ValueError, KeyError) as exc:
        flash(request, str(exc) or "Не вдалося увійти через Telegram", "error")
        return RedirectResponse("/account/login", status_code=303)

    existing = await session.scalar(select(Account).where(Account.telegram_id == tg_id))
    if account is not None:
        # Привязка Telegram к уже открытому аккаунту
        if existing is not None and existing.id != account.id:
            flash(request, "Цей Telegram уже прив'язано до іншого облікового запису", "error")
            return RedirectResponse("/account", status_code=303)
        account.telegram_id = tg_id
        account.telegram_username = data.get("username")
        audit(
            session,
            action="account.telegram_linked",
            entity="account",
            entity_id=account.id,
            actor_type="account",
            actor_id=account.id,
            request=request,
        )
        await session.commit()
        flash(request, "Telegram прив'язано", "ok")
        return RedirectResponse("/account", status_code=303)

    if existing is None:
        existing = Account(
            telegram_id=tg_id,
            telegram_username=data.get("username"),
            first_name=data.get("first_name", "")[:64],
            last_name=data.get("last_name", "")[:64],
        )
        session.add(existing)
        await session.flush()
        audit(
            session,
            action="account.registered",
            entity="account",
            entity_id=existing.id,
            actor_type="account",
            actor_id=existing.id,
            data={"via": "telegram"},
            request=request,
        )
    elif not existing.is_active:
        flash(request, "Обліковий запис заблоковано", "error")
        return RedirectResponse("/account/login", status_code=303)
    existing.last_login_at = datetime.now(UTC)
    audit(
        session,
        action="account.login",
        entity="account",
        entity_id=existing.id,
        actor_type="account",
        actor_id=existing.id,
        data={"via": "telegram"},
        request=request,
    )
    await session.commit()
    auth.login(request, existing)
    return RedirectResponse("/account", status_code=303)
