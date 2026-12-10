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
    partial_prepay_amount: Decimal = Decimal("200.00")
    max_line_qty: int = 999

    np_api_url: str = "https://api.novaposhta.ua/v2.0/json/"
    np_api_key: str = ""
    np_timeout_s: float = 10.0
    np_cache_cities_hours: int = 24
    np_cache_warehouses_hours: int = 6

    telegram_login_bot_username: str = ""
    telegram_login_bot_token: str = ""

    @property
    def telegram_login_enabled(self) -> bool:
        return bool(self.telegram_login_bot_username and self.telegram_login_bot_token)


@lru_cache
def get_settings() -> Settings:
    return Settings()
