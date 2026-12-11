import json
import logging
import re
from datetime import UTC, datetime

from app.config import get_settings

_PHONE = re.compile(r"\+?380\d{9}")


class JsonFormatter(logging.Formatter):
    """JSON-строка на событие; телефоны маскируются."""

    def format(self, record: logging.LogRecord) -> str:
        msg = _PHONE.sub(lambda m: m.group(0)[:-7] + "*****" + m.group(0)[-2:], record.getMessage())
        out = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": msg,
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(get_settings().log_level.upper())
