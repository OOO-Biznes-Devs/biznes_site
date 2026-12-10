"""CRM и склад: /crm (вход сотрудников по логину и паролю, права по ролям)."""

from fastapi import APIRouter

from app.crm import audit_view, auth, customers, finance, orders, products, warehouse

router = APIRouter(prefix="/crm", include_in_schema=False)
for _r in (auth.router, orders.router, warehouse.router, products.router, customers.router, finance.router,
           audit_view.router):  # fmt: skip
    router.include_router(_r)
home_router = auth.home_router
