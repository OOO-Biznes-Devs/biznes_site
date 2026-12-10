"""Служебные команды (до появления CRM).

python -m app.cli make-template catalog.xlsx
python -m app.cli import-catalog catalog.xlsx [--dry-run]
python -m app.cli set-order-number 1391          # следующий заказ будет S-001392
python -m app.cli tier "Постійний 5%" 5
python -m app.cli set-account +380671234567 --price-type wholesale --tier "Постійний 5%"
"""

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db import SessionLocal, engine
from app.logging_setup import setup_logging
from app.models import Account, DiscountTier
from app.services.audit import audit
from app.services.importer import import_catalog, make_template
from app.services.orders import format_order_number
from app.services.utils import normalize_phone


async def _import(path: Path, dry_run: bool) -> int:
    async with SessionLocal() as session:
        res = await import_catalog(session, path, dry_run=dry_run)
    mode = "ПЕРЕВІРКА (нічого не записано)" if dry_run else "ІМПОРТ"
    print(
        f"{mode}: рядків {res.rows_total}, нових {res.created}, оновлено {res.updated}, "
        f"змін залишків {res.stock_changes}, помилок {len(res.errors)}"
    )
    for e in res.errors:
        print("  ", e)
    return 1 if res.errors else 0


async def _set_order_number(last: int) -> int:
    async with SessionLocal() as session:
        await session.execute(text("SELECT setval('order_number_seq', :v, true)"), {"v": last})
        audit(
            session, action="order_number.set", entity="sequence", actor_type="staff", source="cli", data={"last": last}
        )
        await session.commit()
    print(f"Наступне замовлення: {format_order_number(last + 1)}")
    return 0


async def _tier(name: str, percent: Decimal) -> int:
    async with SessionLocal() as session:
        await session.execute(
            pg_insert(DiscountTier)
            .values(name=name, percent=percent)
            .on_conflict_do_update(index_elements=[DiscountTier.name], set_={"percent": percent})
        )
        await session.commit()
    print(f"Рівень «{name}»: {percent}%")
    return 0


async def _set_account(phone: str, price_type: str | None, tier: str | None) -> int:
    async with SessionLocal() as session:
        account = await session.scalar(select(Account).where(Account.phone == normalize_phone(phone)))
        if account is None:
            print("Обліковий запис з таким телефоном не знайдено", file=sys.stderr)
            return 1
        before = {"price_type": account.price_type, "tier": account.discount_tier_id}
        if price_type:
            account.price_type = price_type
        if tier is not None:
            if tier == "":
                account.discount_tier_id = None
            else:
                t = await session.scalar(select(DiscountTier).where(DiscountTier.name == tier))
                if t is None:
                    print(f"Рівень «{tier}» не знайдено", file=sys.stderr)
                    return 1
                account.discount_tier_id = t.id
        audit(
            session,
            action="account.pricing_changed",
            entity="account",
            entity_id=account.id,
            actor_type="staff",
            source="cli",
            data={"before": before, "after": {"price_type": account.price_type, "tier": account.discount_tier_id}},
        )
        await session.commit()
    print("Збережено")
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("make-template", help="створити шаблон Excel")
    s.add_argument("path", type=Path)
    s = sub.add_parser("import-catalog", help="імпорт каталогу та залишків з Excel")
    s.add_argument("path", type=Path)
    s.add_argument("--dry-run", action="store_true", help="лише перевірити")
    s = sub.add_parser("set-order-number", help="номер останнього виданого замовлення")
    s.add_argument("last", type=int)
    s = sub.add_parser("tier", help="створити/змінити рівень знижки")
    s.add_argument("name")
    s.add_argument("percent", type=Decimal)
    s = sub.add_parser("set-account", help="ціни для облікового запису")
    s.add_argument("phone")
    s.add_argument("--price-type", choices=["retail", "wholesale"])
    s.add_argument("--tier", help="назва рівня; порожній рядок — прибрати")
    args = p.parse_args(argv)

    if args.cmd == "make-template":
        make_template(args.path)
        print(f"Шаблон: {args.path}")
        return 0

    async def run() -> int:
        try:
            if args.cmd == "import-catalog":
                return await _import(args.path, args.dry_run)
            if args.cmd == "set-order-number":
                return await _set_order_number(args.last)
            if args.cmd == "tier":
                return await _tier(args.name, args.percent)
            if args.cmd == "set-account":
                return await _set_account(args.phone, args.price_type, args.tier)
            return 2
        finally:
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
