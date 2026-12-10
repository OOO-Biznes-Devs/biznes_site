"""Корзина и оформление заказа (без регистрации)."""

from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import DELIVERY_METHODS, PAYMENT_METHODS, Order, Variant
from app.services import novaposhta as np
from app.services.availability import availability
from app.services.cart import CartView, load_cart, read_cart, write_cart
from app.services.orders import CheckoutData, EmptyCart, NotEnoughStock, create_order, order_summary_text
from app.services.security import check_csrf
from app.services.utils import InvalidPhone, normalize_phone
from app.web import flash, render

router = APIRouter()

SESSION_ORDERS = "my_orders"  # номера заказов, оформленных в этой сессии
FIELDS = (
    "first_name", "last_name", "phone", "delivery_method",
    "np_city_ref", "np_city_name", "np_warehouse_ref", "np_warehouse_name",
    "up_city", "up_branch", "payment_method", "comment",
)  # fmt: skip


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
async def cart_page(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    cart = await load_cart(session, request)
    for message in cart.messages:
        flash(request, message, "warn")
    return await render(request, "cart.html", session, cart=cart, noindex=True)


@router.post("/cart/add")
async def cart_add(
    request: Request,
    variant_id: int = Form(...),
    qty: str = Form("1"),
    next: str = Form(""),
    csrf_token: str = Form(""),
    session: AsyncSession = Depends(get_session),
) -> Response:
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
) -> Response:
    check_csrf(request, csrf_token)
    cart = read_cart(request)
    if variant_id in cart:
        cart[variant_id] = min(_parse_qty(qty), get_settings().max_line_qty)
        write_cart(request, cart)
    # остаток проверит load_cart на странице корзины
    return RedirectResponse("/cart", status_code=303)


async def _render_checkout(
    request: Request,
    session: AsyncSession,
    cart: CartView,
    form: dict[str, str],
    errors: dict[str, str],
    status_code: int = 200,
) -> Response:
    return await render(
        request,
        "checkout.html",
        session,
        status_code=status_code,
        cart=cart,
        form=form,
        errors=errors,
        delivery_methods=DELIVERY_METHODS,
        payment_methods=PAYMENT_METHODS,
        noindex=True,
    )


@router.get("/checkout")
async def checkout_page(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    cart = await load_cart(session, request)
    if not cart.lines:
        for message in cart.messages:
            flash(request, message, "warn")
        return RedirectResponse("/cart", status_code=303)
    form = dict(request.session.get("checkout_last") or {})  # подставляем прошлые данные клиента
    form.setdefault("delivery_method", "np")
    return await _render_checkout(request, session, cart, form, {})


async def _validate_np(session: AsyncSession, form: dict[str, str], errors: dict[str, str]) -> tuple[str, str, bool]:
    """Проверяет, что отделение относится к выбранному городу. Возвращает (город, отделение, verified)."""
    city_name, wh_name = form["np_city_name"][:200], form["np_warehouse_name"][:300]
    if not np.is_ref(form["np_city_ref"]):
        errors["np_city"] = "Оберіть місто зі списку"
        return city_name, wh_name, True
    if not np.is_ref(form["np_warehouse_ref"]):
        errors["np_warehouse"] = "Оберіть відділення або поштомат зі списку"
        return city_name, wh_name, True
    try:
        city = await np.get_city(session, form["np_city_ref"])
        wh = await np.find_warehouse(session, form["np_city_ref"], form["np_warehouse_ref"])
    except np.NovaPoshtaError:
        # НП недоступна — принимаем заказ, менеджер проверит адрес вручную.
        if not city_name or not wh_name:
            errors["np_warehouse"] = "Оберіть місто та відділення"
        return city_name, wh_name, False
    if city is None:
        errors["np_city"] = "Місто не знайдено, оберіть зі списку ще раз"
    elif wh is None:
        errors["np_warehouse"] = "Відділення не знайдено в цьому місті, оберіть ще раз"
    else:
        city_name, wh_name = city.label, wh.name
    return city_name, wh_name, True


@router.post("/checkout")
async def checkout_submit(request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    form_data = await request.form()
    check_csrf(request, form_data.get("csrf_token"))
    form = {k: str(form_data.get(k, "")).strip() for k in FIELDS}
    errors: dict[str, str] = {}

    for field, label in (("first_name", "ім'я"), ("last_name", "прізвище")):
        if not form[field]:
            errors[field] = f"Вкажіть {label}"
        elif len(form[field]) > 64:
            errors[field] = "Занадто довге значення"
    phone = ""
    try:
        phone = normalize_phone(form["phone"])
    except InvalidPhone as exc:
        errors["phone"] = str(exc)

    delivery = form["delivery_method"]
    payment: str | None = form["payment_method"] or None
    if delivery not in DELIVERY_METHODS:
        errors["delivery_method"] = "Оберіть спосіб доставки"
    if payment is not None and payment not in PAYMENT_METHODS:
        errors["payment_method"] = "Оберіть спосіб оплати"
    if delivery == "ukrposhta":
        # Укрпошта — лише за 100% передоплати
        if payment not in (None, "full"):
            errors["payment_method"] = "Укрпоштою відправляємо лише за повної передоплати"
        payment = "full"
    form["comment"] = form["comment"][:1000]

    city_name = branch_name = ""
    np_city_ref = np_wh_ref = None
    np_verified = True
    if delivery == "np":
        city_name, branch_name, np_verified = await _validate_np(session, form, errors)
        np_city_ref, np_wh_ref = form["np_city_ref"] or None, form["np_warehouse_ref"] or None
    elif delivery == "ukrposhta":
        city_name, branch_name = form["up_city"][:200], form["up_branch"][:300]
        if not city_name:
            errors["up_city"] = "Вкажіть населений пункт"
        if not branch_name:
            errors["up_branch"] = "Вкажіть індекс або адресу відділення"

    cart = await load_cart(session, request)
    if not cart.lines:
        flash(request, "Кошик порожній", "warn")
        return RedirectResponse("/cart", status_code=303)
    if errors:
        return await _render_checkout(request, session, cart, form, errors, 422)

    data = CheckoutData(
        first_name=form["first_name"],
        last_name=form["last_name"],
        phone=phone,
        delivery_method=delivery,
        city_name=city_name,
        branch_name=branch_name,
        np_city_ref=np_city_ref,
        np_warehouse_ref=np_wh_ref,
        np_verified=np_verified,
        payment_method=payment,
        comment=form["comment"],
    )
    try:
        order = await create_order(session, {line.variant.id: line.qty for line in cart.lines}, data, request)
    except NotEnoughStock as exc:
        for m in ["Поки ви оформлювали замовлення, залишки змінилися:", *exc.problems]:
            flash(request, m, "error")
        cart = await load_cart(session, request)
        return await _render_checkout(request, session, cart, form, errors, 409)
    except EmptyCart:
        return RedirectResponse("/cart", status_code=303)

    write_cart(request, {})
    request.session["checkout_last"] = {k: form[k] for k in FIELDS if k not in ("comment", "payment_method")}
    mine = request.session.get(SESSION_ORDERS, [])
    request.session[SESSION_ORDERS] = (mine + [order.number])[-10:]
    return RedirectResponse(f"/order/{order.number}", status_code=303)


@router.get("/order/{number}")
async def order_done(number: str, request: Request, session: AsyncSession = Depends(get_session)) -> Response:
    """Страница «Дякуємо». Доступна только из сессии, где заказ оформлен."""
    if number not in request.session.get(SESSION_ORDERS, []):
        raise HTTPException(404)
    order = await session.scalar(select(Order).where(Order.number == number))
    if order is None:
        raise HTTPException(404)
    return await render(
        request, "order_done.html", session, order=order, summary=order_summary_text(order), noindex=True
    )
