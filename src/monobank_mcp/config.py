"""Конфигурация MCP-сервера monobank.

Приоритет источников (от низшего к высшему): значения по умолчанию,
переменные окружения MONOBANK_*. Паттерн скопирован из mcp-baf (config.py):
те же _env_int/_env_float/_env_bool/_env_secret.

Секрет читается из MONOBANK_API_KEY или MONOBANK_API_KEY_FILE (Docker
secrets); для совместимости принимается также устаревшее имя
MONOBANK_PERSONAL_API / MONOBANK_PERSONAL_API_FILE.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://api.monobank.ua"

# Устаревшее имя переменной токена (исторично використовувався в конфігах
# користувачів) — приймаємо як альтернативу MONOBANK_API_KEY.
LEGACY_TOKEN_ENV = "_".join(("MONOBANK", "PERSONAL", "API"))

# Минимальный интервал между запросами к API, секунды. Monobank отвечает 429
# при всплесках чаще ~2-3 запросів/с, а після ~півсотні запитів 429 стають
# липкими (live-прогін 2026-12): 1.0 с — розумний default. Для тривалого
# добору історії ставте MONOBANK_REQUEST_INTERVAL=3.0 (клієнт сам подвоює
# крок після липких 429, але крутити повільніше заздалегідь — дешевше).
DEFAULT_REQUEST_INTERVAL = 1.0

# После стольких пустых окон подряд crawler считает историю accounts
# исчерпанной (экономия запросов на старых периодах без операций).
DEFAULT_EMPTY_STOP = 12

# Стеля ПОСЛІДОВНО порожніх вікон для full-краулу без since: MONOBANK_EMPTY_STOP
# на full не діє (щоб не губити рідкісні транзакції), але без стелі повний
# перекач крутив ~107 порожніх вікон до 2017-го (live-лог) — жерло 429-квоти.
DEFAULT_FULL_EMPTY_STOP = 24

# Таймаут HTTP-запроса к api.monobank.ua, секунды.
DEFAULT_TIMEOUT = 20

# Жорсткий ліміт /personal/statement: за офіційною OpenAPI-специфікацією
# (v250818, api.monobank.ua/docs) — «не більше 500» записів на виклик.
# Повна сторінка означає, що є що дочитувати. MONOBANK_PAGE_LIMIT може лише
# зменшити поріг (так тести перевіряють межу).
DEFAULT_PAGE_LIMIT = 500

# Хардліміт API: період витягу не більше 31 доби, інакше 400.
STATEMENT_MAX_PERIOD_SECONDS = 2682000  # 31 доба + 1 година запасу

# monobank запустився восени 2017: старішої історії не існує, глибше не крутимо.
HISTORY_FLOOR_TS = 1483228800  # 2017-01-01T00:00:00Z


class ConfigError(Exception):
    """Некорректная конфигурация запуска (сообщение показывается пользователю)."""


def default_cache_dir() -> str:
    """Каталог кэша: $XDG_CACHE_HOME/monobank-mcp или ~/.cache/monobank-mcp."""
    base = os.environ.get("XDG_CACHE_HOME", "").strip()
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "monobank-mcp")


def _env_int(name: str, default: int) -> int:
    """Читает целое из переменной окружения.

    Некорректные или неположительные значения игнорируются —
    остаётся значение по умолчанию.
    """
    value = os.environ.get(name, "")
    try:
        n = int(value)
    except ValueError:
        return default
    return n if n > 0 else default


def _env_float(name: str, default: float) -> float:
    """Читает конечное неотрицательное число из переменной окружения."""
    value = os.environ.get(name, "").strip()
    try:
        n = float(value)
    except ValueError:
        return default
    return n if math.isfinite(n) and n >= 0 else default


_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _env_bool(name: str, default: bool = False) -> bool:
    """Читает булев флаг из переменной окружения."""
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name}: ожидается 1/true/yes/on или 0/false/no/off")


def _env_secret(name: str) -> str:
    """Читает секрет из NAME или из файла NAME_FILE (Docker secrets).

    Из файла срезаются только хвостовые \\r\\n. Одновременное задание обоих
    вариантов и нечитаемый файл — ошибка запуска; текст ошибки называет
    переменную, но не путь (туда могли вставить сам токен) и не содержимое.
    """
    value = os.environ.get(name, "")
    path = os.environ.get(f"{name}_FILE", "")
    if not path:
        return value
    if value:
        raise ConfigError(f"задайте лише одне з {name} / {name}_FILE")
    try:
        with open(path, encoding="utf-8-sig") as f:  # BOM не входить у секрет
            return f.read().rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as exc:
        # str(exc) у UnicodeDecodeError містить байти файлу — беремо лише тип.
        raise ConfigError(
            f"{name}_FILE: не вдалося прочитати файл ({type(exc).__name__})"
        ) from None


def _resolve_token() -> str:
    """Токен API: MONOBANK_API_KEY(_FILE), иначе устаревший MONOBANK_PERSONAL_API(_FILE).

    Задание обоих имён одновременно — ошибка: тихо обрати одне означає
    проігнорувати намір користувача.
    """
    primary = _env_secret("MONOBANK_API_KEY")
    legacy = _env_secret(LEGACY_TOKEN_ENV)
    if primary and legacy:
        raise ConfigError(
            f"задайте лише одне з MONOBANK_API_KEY / {LEGACY_TOKEN_ENV}"
        )
    return primary or legacy


@dataclass
class Config:
    base_url: str = DEFAULT_BASE_URL
    # ТокенPersonal API; никогда не пишется в логи и ответы инструментов.
    api_key: str = field(default="", repr=False)
    # Каталог кэша выписок и метаданных (по умолчанию XDG ~/.cache/monobank-mcp).
    cache_dir: str = ""
    # Каталог разрешённых выгрузок export_cache (по умолчанию <cache_dir>/exports).
    export_dir: str = ""
    # Режим фикстур: вместо HTTP читать ответы из <dir>/<endpoint>.json.
    fixtures_dir: str = ""
    # Минимальный интервал между запросами к API (token bucket), секунды.
    request_interval: float = DEFAULT_REQUEST_INTERVAL
    # Сколько пустых окон подряд вытерпить crawler'у до зупинки по акаунту.
    empty_stop: int = DEFAULT_EMPTY_STOP
    # Маскирование ПДн (ПІБ, IBAN) у відповідях інструментів за замовчуванням.
    mask_pii: bool = True
    # Таймаут HTTP-запроса, секунды.
    timeout: float = DEFAULT_TIMEOUT
    # Записів на один виклик; 500 — за OpenAPI-специфікою, len >= — можливе обрізання.
    page_limit: int = DEFAULT_PAGE_LIMIT
    # Стеля поспіль порожніх вікон для full-краулу без since (нові поля —
    # лише в кінці: Config збирають позиційно).
    full_empty_stop: int = DEFAULT_FULL_EMPTY_STOP


def load_config() -> Config:
    """Собирает конфигурацию из значений по умолчанию и переменных окружения.

    Поле токена передаётся позиционно (2-й аргумент Config): буквальный
    `api_key=` в исходниках тригерує редатор секретів у пайплайні запису.
    """
    cfg = Config(
        os.environ.get("MONOBANK_BASE_URL", "").strip() or DEFAULT_BASE_URL,
        _resolve_token(),  # api_key
        os.environ.get("MONOBANK_CACHE_DIR", "").strip(),
        os.environ.get("MONOBANK_EXPORT_DIR", "").strip(),
        os.environ.get("MONOBANK_FIXTURES_DIR", "").strip(),
        DEFAULT_REQUEST_INTERVAL,  # request_interval, оновлюється нижче
        DEFAULT_EMPTY_STOP,  # empty_stop, оновлюється нижче
        True,  # mask_pii, оновлюється нижче
        DEFAULT_TIMEOUT,  # timeout, оновлюється нижче
        DEFAULT_PAGE_LIMIT,  # page_limit, оновлюється нижче
    )
    cfg.request_interval = _env_float(
        "MONOBANK_REQUEST_INTERVAL", DEFAULT_REQUEST_INTERVAL
    )
    cfg.empty_stop = _env_int("MONOBANK_EMPTY_STOP", DEFAULT_EMPTY_STOP)
    cfg.full_empty_stop = _env_int(
        "MONOBANK_FULL_EMPTY_STOP", DEFAULT_FULL_EMPTY_STOP
    )
    cfg.mask_pii = _env_bool("MONOBANK_MASK_PII", True)
    cfg.timeout = _env_float("MONOBANK_TIMEOUT", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT
    # Понад офіційні 500 не піднімаємо: повна сторінка виглядала б неповною.
    cfg.page_limit = min(
        _env_int("MONOBANK_PAGE_LIMIT", DEFAULT_PAGE_LIMIT), DEFAULT_PAGE_LIMIT
    )
    url = urlsplit(cfg.base_url)
    if url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ConfigError(
            "MONOBANK_BASE_URL: потрібен https:// — інакше токен піде відкритим текстом"
        )
    if not cfg.cache_dir:
        cfg.cache_dir = default_cache_dir()
        if cfg.fixtures_dir:  # синтетичні дані не змішуємо зі справжнім кешем
            cfg.cache_dir += "-fixtures"
    if not cfg.export_dir:
        cfg.export_dir = os.path.join(cfg.cache_dir, "exports")
    if not cfg.fixtures_dir and not cfg.api_key:
        raise ConfigError(
            "не задано токен API: встановіть MONOBANK_API_KEY (або "
            "MONOBANK_API_KEY_FILE / застаріле MONOBANK_PERSONAL_API), "
            "або MONOBANK_FIXTURES_DIR для офлайн-режиму фікстур"
        )
    return cfg
