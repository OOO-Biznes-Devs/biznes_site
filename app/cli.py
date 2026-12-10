"""Служебные команды.

python -m app.cli create-staff owner --name "Власник" --role owner   # пароль спросит
python -m app.cli make-template catalog.xlsx
python -m app.cli import-catalog catalog.xlsx [--dry-run]
python -m app.cli set-order-number 1391          # следующий заказ будет S-001392
"""

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

from sqlalchemy import text

from app.db import SessionLocal, engine
from app.logging_setup import setup_logging
from app.services.audit import audit
from app.services.importer import import_catalog, make_template
from app.services.orders import format_order_number
from app.services.staff import StaffError, create_staff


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


async def _create_staff(login: str, name: str, role: str) -> int:
    # Пароль — из переменной окружения (для скриптов) или с клавиатуры; не в аргументах (история shell).
    password = os.environ.get("STAFF_PASSWORD") or getpass.getpass("Пароль (від 10 символів): ")
    async with SessionLocal() as session:
        try:
            staff = await create_staff(session, login=login, name=name or login, role=role, password=password)
        except StaffError as e:
            print(f"Помилка: {e}")
            return 1
        audit(
            session,
            action="staff.created",
            entity="staff",
            entity_id=staff.id,
            actor_type="system",
            source="cli",
            data={"login": staff.login, "role": role},
        )
        await session.commit()
    print(f"Створено: {login} ({role}). Вхід: /crm/login")
    return 0


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    p = argparse.ArgumentParser(prog="python -m app.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("create-staff", help="створити співробітника CRM")
    s.add_argument("login")
    s.add_argument("--name", default="")
    s.add_argument("--role", default="owner", choices=["owner", "manager", "warehouse", "accountant"])
    s = sub.add_parser("make-template", help="створити шаблон Excel")
    s.add_argument("path", type=Path)
    s = sub.add_parser("import-catalog", help="імпорт каталогу та залишків з Excel")
    s.add_argument("path", type=Path)
    s.add_argument("--dry-run", action="store_true", help="лише перевірити")
    s = sub.add_parser("set-order-number", help="номер останнього виданого замовлення")
    s.add_argument("last", type=int)
    args = p.parse_args(argv)

    if args.cmd == "make-template":
        make_template(args.path)
        print(f"Шаблон: {args.path}")
        return 0

    async def run() -> int:
        try:
            if args.cmd == "import-catalog":
                return await _import(args.path, args.dry_run)
            if args.cmd == "create-staff":
                return await _create_staff(args.login, args.name, args.role)
            if args.cmd == "set-order-number":
                return await _set_order_number(args.last)
            return 2
        finally:
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
