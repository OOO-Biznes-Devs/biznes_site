"""Процесс ботов: два бота (long polling), отправка очереди и автоотмена.

python -m app.bots
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.bots import manager, warehouse
from app.bots.common import AccessMiddleware
from app.bots.sender import Messenger, process_outbox
from app.config import get_settings
from app.db import SessionLocal
from app.logging_setup import setup_logging
from app.services.workflow import auto_cancel_expired

log = logging.getLogger("bots")


async def outbox_loop(bots: dict[str, Messenger], chat_ids: dict[str, list[int]], interval: float) -> None:
    while True:
        try:
            async with SessionLocal() as session:
                while await process_outbox(session, bots, chat_ids):
                    pass
        except Exception:
            log.exception("outbox loop error")
        await asyncio.sleep(interval)


async def auto_cancel_loop(interval: int) -> None:
    while True:
        try:
            async with SessionLocal() as session:
                cancelled = await auto_cancel_expired(session)
            if cancelled:
                log.info("auto-cancelled: %s", ", ".join(cancelled))
        except Exception:
            log.exception("auto-cancel error")
        await asyncio.sleep(interval)


def _dispatcher(router: Any, allowed: list[int]) -> Dispatcher:
    dp = Dispatcher()
    access = AccessMiddleware(allowed)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)
    dp.include_router(router)
    return dp


async def main() -> None:
    setup_logging()
    s = get_settings()
    props = DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True)
    bots: dict[str, Messenger] = {}
    tasks: list[Any] = []
    for name, token, ids, router in (
        ("manager", s.tg_manager_bot_token, s.manager_ids, manager.router),
        ("warehouse", s.tg_warehouse_bot_token, s.warehouse_ids, warehouse.router),
    ):
        if not token:
            log.warning("%s bot: token not set, skipped (notifications stay queued)", name)
            continue
        if not ids:
            log.warning("%s bot: no staff IDs set, nobody will receive messages", name)
        bot = Bot(token, default=props)
        bots[name] = bot
        tasks.append(_dispatcher(router, ids).start_polling(bot, handle_signals=False))
    chat_ids = {"manager": s.manager_ids, "warehouse": s.warehouse_ids}
    tasks.append(outbox_loop(bots, chat_ids, s.tg_outbox_interval_s))
    tasks.append(auto_cancel_loop(s.auto_cancel_interval_s))
    log.info("bots started: %s", ", ".join(bots) or "none")
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
