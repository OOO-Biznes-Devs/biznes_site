import re
from decimal import ROUND_HALF_UP, Decimal

_UA_TRANSLIT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "h",
    "ґ": "g",
    "д": "d",
    "е": "e",
    "є": "ie",
    "ж": "zh",
    "з": "z",
    "и": "y",
    "і": "i",
    "ї": "i",
    "й": "i",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ь": "",
    "ю": "iu",
    "я": "ia",
    "ё": "io",
    "ы": "y",
    "э": "e",
    "ъ": "",
    "'": "",
    "’": "",
}


def slugify(value: str) -> str:
    value = "".join(_UA_TRANSLIT.get(ch, ch) for ch in value.lower())
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    return value or "item"


class InvalidPhone(ValueError):
    pass


def normalize_phone(raw: str) -> str:
    """Любой ввод украинского мобильного → +380XXXXXXXXX."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10 and digits.startswith("0"):
        digits = "38" + digits
    elif len(digits) == 9:
        digits = "380" + digits
    if not (len(digits) == 12 and digits.startswith("380")):
        raise InvalidPhone("Невірний номер телефону. Приклад: 067 123 45 67")
    return "+" + digits


def money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def fmt_money(value: Decimal | int) -> str:
    """1292 → «1292.00» (как в автоответах учётки)."""
    return f"{money(value):.2f}"


def fmt_uah(value: Decimal | int) -> str:
    """1119 → «1 119 ₴», 1119.5 → «1 119.50 ₴» (для сайта)."""
    m = money(value)
    whole = f"{int(m):,}".replace(",", "\u00a0")
    cents = m - int(m)
    return f"{whole}{f'{cents:.2f}'[1:] if cents else ''}\u00a0₴"
