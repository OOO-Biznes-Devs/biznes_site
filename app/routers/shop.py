"""Корзина и оформление заказа."""

from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import PAYMENT_METHODS, Account, Order, Variant
from app.services import novaposhta as np
from app.services.auth import check_csrf, current_account
from app.services.availability import availability
from app.services.cart import load_cart, read_cart, write_cart
from app.services.orders import CheckoutData, EmptyCart, NotEnoughStock, create_order, order_summary_text
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash, render

router = APIRouter()

SESSION_ORDERS = "my_orders"  # номера заказов, оформленных в этой сессии


def _safe_next(url: str | None, default: str) -> str:
    """Редирект только на свой сайт."""
    if not url:
        return default
    parsed = urlparse(url)
    if parsed.scheme or parsed.netloc or not url.startswith("/") or url.startswith("//"):
        return default
    return url


def _parse_qty(raw: str) -> int:
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 1


@router.get("/cart")
async def cart_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    cart = await load_cart(session, request, account)
    for message in cart.messages:
        flash(request, message, "warn")
    return await render(request, "cart.html", session, account, cart=cart, noindex=True)


@router.post("/cart/add")
async def cart_add(
    request: Request,
    variant_id: int = Form(...),
    qty: str = Form("1"),
    next: str = Form(""),
    csrf_token: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    check_csrf(request, csrf_token)
    variant = await session.get(Variant, variant_id)
    if variant is None or not variant.is_active or not variant.product.is_active:
        raise HTTPException(404)
    avail = availability(variant)
    back = _safe_next(next, "/cart")
    if not avail.can_buy:
        flash(request, "Цього товару немає в наявності", "error")
        return RedirectResponse(back, status_code=303)
    cart = read_cart(request)
    wanted = cart.get(variant.id, 0) + max(_parse_qty(qty), 1)
    max_qty = avail.max_qty(get_settings().max_line_qty)
    if wanted > max_qty:
        wanted = max_qty
        flash(request, f"Доступно лише {max_qty} шт — додано максимум.", "warn")
    else:
        flash(request, f"«{variant.title}» додано до кошика", "ok")
    cart[variant.id] = wanted
    write_cart(request, cart)
    return RedirectResponse(back, status_code=303)


@router.post("/cart/update")
async def cart_update(
    request: Request,
    variant_id: int = Form(...),
    qty: str = Form("1"),
    csrf_token: str = Form(""),
):
    check_csrf(request, csrf_token)
    cart = read_cart(request)
    if variant_id in cart:
        cart[variant_id] = min(_parse_qty(qty), get_settings().max_line_qty)
        write_cart(request, cart)
    # остаток проверит load_cart на странице корзины
    return RedirectResponse("/cart", status_code=303)


def _checkout_defaults(account: Account | None) -> dict:
    if account is None:
        return {"payment_method": "prepay"}
    return {
        "last_name": account.last_name,
        "first_name": account.first_name,
        "phone": account.phone or "",
        "email": account.email or "",
        "payment_method": "prepay",
    }


@router.get("/checkout")
async def checkout_page(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    cart = await load_cart(session, request, account)
    if not cart.lines:
        for message in cart.messages:
            flash(request, message, "warn")
        return RedirectResponse("/cart", status_code=303)
    return await render(
        request,
        "checkout.html",
        session,
        account,
        cart=cart,
        form=_checkout_defaults(account),
        errors={},
        payment_methods=PAYMENT_METHODS,
        noindex=True,
    )


@router.post("/checkout")
async def checkout_submit(
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    form_data = await request.form()
    check_csrf(request, form_data.get("csrf_token"))
    form = {
        k: str(form_data.get(k, "")).strip()
        for k in (
            "last_name",
            "first_name",
            "middle_name",
            "phone",
            "email",
            "np_city_ref",
            "np_city_name",
            "np_warehouse_ref",
            "np_warehouse_name",
            "payment_method",
            "comment",
            "agree",
        )
    }
    errors: dict[str, str] = {}
    for field, label in (("last_name", "прізвище"), ("first_name", "ім'я")):
        if not form[field]:
            errors[field] = f"Вкажіть {label}"
        elif len(form[field]) > 64:
            errors[field] = "Занадто довге значення"
    if len(form["middle_name"]) > 64:
        errors["middle_name"] = "Занадто довге значення"
    phone = ""
    try:
        phone = normalize_phone(form["phone"])
    except InvalidPhone as exc:
        errors["phone"] = str(exc)
    email = form["email"].lower() or None
    if email and ("@" not in email or len(email) > 200):
        errors["email"] = "Невірний email"
    if form["payment_method"] not in PAYMENT_METHODS:
        errors["payment_method"] = "Оберіть спосіб оплати"
    if form["agree"] != "1":
        errors["agree"] = "Потрібна згода на обробку персональних даних"
    form["comment"] = form["comment"][:1000]

    # Нова Пошта: проверяем, что отделение принадлежит выбранному городу.
    np_verified = True
    city_name, wh_name = form["np_city_name"][:200], form["np_warehouse_name"][:300]
    if not np.is_ref(form["np_city_ref"]):
        errors["np_city"] = "Оберіть місто зі списку"
    elif not np.is_ref(form["np_warehouse_ref"]):
        errors["np_warehouse"] = "Оберіть відділення або поштомат зі списку"
    else:
        try:
            city = await np.get_city(session, form["np_city_ref"])
            wh = await np.find_warehouse(session, form["np_city_ref"], form["np_warehouse_ref"])
            if city is None:
                errors["np_city"] = "Місто не знайдено, оберіть зі списку ще раз"
            elif wh is None:
                errors["np_warehouse"] = "Відділення не знайдено в цьому місті, оберіть ще раз"
            else:
                city_name, wh_name = city.label, wh.name
        except np.NovaPoshtaError:
            # НП недоступна — принимаем заказ, менеджер проверит адрес вручную.
            np_verified = False
            if not city_name or not wh_name:
                errors["np_warehouse"] = "Оберіть місто та відділення"

    cart_view = await load_cart(session, request, account)
    if not cart_view.lines:
        flash(request, "Кошик порожній", "warn")
        return RedirectResponse("/cart", status_code=303)

    async def rerender(status: int = 422, messages: list[str] | None = None):
        for m in messages or []:
            flash(request, m, "error")
        return await render(
            request,
            "checkout.html",
            session,
            account,
            status_code=status,
            cart=cart_view,
            form=form,
            errors=errors,
            payment_methods=PAYMENT_METHODS,
            noindex=True,
        )

    if errors:
        return await rerender()

    data = CheckoutData(
        last_name=form["last_name"],
        first_name=form["first_name"],
        middle_name=form["middle_name"],
        phone=phone,
        email=email,
        np_city_ref=form["np_city_ref"],
        np_city_name=city_name,
        np_warehouse_ref=form["np_warehouse_ref"],
        np_warehouse_name=wh_name,
        np_verified=np_verified,
        payment_method=form["payment_method"],
        comment=form["comment"],
    )
    cart = {line.variant.id: line.qty for line in cart_view.lines}
    try:
        order = await create_order(session, cart, data, account, request)
    except NotEnoughStock as exc:
        cart_view = await load_cart(session, request, account)
        return await rerender(409, ["Поки ви оформлювали замовлення, залишки змінилися:", *exc.problems])
    except EmptyCart:
        return RedirectResponse("/cart", status_code=303)

    write_cart(request, {})
    mine = request.session.get(SESSION_ORDERS, [])
    request.session[SESSION_ORDERS] = (mine + [order.number])[-10:]
    return RedirectResponse(f"/order/{order.number}", status_code=303)


@router.get("/order/{number}")
async def order_done(
    number: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    account: Account | None = Depends(current_account),
):
    """Страница «Дякуємо». Доступна только тому, кто оформил заказ."""
    order = await session.scalar(select(Order).where(Order.number == number))
    allowed = order is not None and (
        number in request.session.get(SESSION_ORDERS, []) or (account is not None and order.account_id == account.id)
    )
    if not allowed:
        raise HTTPException(404)
    return await render(
        request,
        "order_done.html",
        session,
        account,
        order=order,
        summary=order_summary_text(order),
        noindex=True,
    )
