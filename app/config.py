from decimal import Decimal
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Все настройки и секреты читаются из окружения / .env."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://shop:shop@db:5432/shop"
    db_nullpool: bool = False  # для тестов
    secret_key: str = "change-me"
    debug: bool = False
    session_https_only: bool = True
    log_level: str = "INFO"

    site_url: str = "http://localhost"
    site_name: str = "Філамент UA"
    seller_name: str = "ФОП"  # для політики конфіденційності
    seller_phone: str = ""
    seller_email: str = ""

    order_number_prefix: str = "S-"
    order_number_width: int = 6
    order_unpaid_ttl_days: int = 5
    advance_amount: Decimal = Decimal("500.00")  # аванс для «Перше замовлення»
    max_line_qty: int = 999

    np_api_url: str = "https://api.novaposhta.ua/v2.0/json/"
    np_api_key: str = ""
    np_timeout_s: float = 10.0
    np_cache_cities_hours: int = 24
    np_cache_warehouses_hours: int = 6

    pickup_address: str = "вул. Космонавтів, 30"
    pickup_hours: str = "щодня 9–18"

    # Telegram: два бота. *_IDS — Telegram ID сотрудников через запятую.
    tg_manager_bot_token: str = ""
    tg_manager_ids: str = ""
    tg_warehouse_bot_token: str = ""
    tg_warehouse_ids: str = ""
    tg_outbox_interval_s: float = 2.0
    auto_cancel_interval_s: int = 600

    # Файлы наклеек ТТН (не публичная папка; общая для web и bots)
    labels_dir: str = "data/labels"
    label_max_bytes: int = 5 * 1024 * 1024

    # Цвет акцента CRM: mint / green / orange
    crm_accent: str = "mint"

    # REST API /api/v1 (только чтение): "имя:токен,имя2:токен2"; пусто — API выключен.
    api_tokens: str = ""

    @staticmethod
    def _ids(raw: str) -> list[int]:
        return [int(x) for x in raw.replace(" ", "").split(",") if x.lstrip("-").isdigit()]

    @property
    def manager_ids(self) -> list[int]:
        return self._ids(self.tg_manager_ids)

    @property
    def warehouse_ids(self) -> list[int]:
        return self._ids(self.tg_warehouse_ids)

    @property
    def api_token_map(self) -> dict[str, str]:
        """{токен: имя клиента API}. Токены короче 24 символов игнорируются."""
        out = {}
        for part in self.api_tokens.split(","):
            name, _, token = part.strip().partition(":")
            if name and len(token) >= 24:
                out[token] = name
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
