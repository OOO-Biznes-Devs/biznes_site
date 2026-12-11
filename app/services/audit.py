import logging

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditLog

log = logging.getLogger("audit")


def client_ip(request: Request | None) -> str | None:
    if request is None:
        return None
    fwd = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else None)


def audit(
    session: AsyncSession,
    *,
    action: str,
    entity: str,
    entity_id: int | None = None,
    actor_type: str = "customer",
    actor_id: int | None = None,
    data: dict | None = None,
    source: str = "site",
    request: Request | None = None,
) -> None:
    """Добавляет запись в audit_log в текущей транзакции и дублирует в лог."""
    session.add(
        AuditLog(
            action=action,
            entity=entity,
            entity_id=entity_id,
            actor_type=actor_type,
            actor_id=actor_id,
            data=data or {},
            source=source,
            ip=client_ip(request),
        )
    )
    log.info("%s %s#%s by %s:%s", action, entity, entity_id, actor_type, actor_id)
