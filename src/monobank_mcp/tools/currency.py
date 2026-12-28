"""Інструмент get_currency_rates: курси monobank (публічний /bank/currency).

Формат відповіді — офіційний CurrencyInfo (перевірено живим запитом до
api.monobank.ua 2026-12-28): {"currencyCodeA": 840, "currencyCodeB": 980,
"date": <unix>, "rateBuy": .., "rateSell": .., "rateCross": .. (опційно)} —
НЕ приватівський {cCode, cName, cBuy, cSell, cRate, rateDate}. Запис без
числових кодів пари або без жодного курсу (наприклад приватівської форми)
ігнорується повністю. Натомість у валідного запису rateBuy/rateSell можуть
бути null: monobank віддає деякі пари (наприклад GBP/UAH) лише через
rateCross — конвертація (common.rate_lookup) бере його, тож null у цих
полях — норма, а не прихована помилка.
"""

from __future__ import annotations

from datetime import datetime

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from monobank_mcp.client import MonobankClient, SafeError
from monobank_mcp.config import Config
from monobank_mcp.cache import CacheStore
from monobank_mcp.tools.common import KYIV, positive_rate, to_json

# ISO 4217 numeric -> alpha. Невідомий код залишається лише числовим.
CURRENCY_ALPHA = {
    980: "UAH",
    840: "USD",
    978: "EUR",
    985: "PLN",
    356: "INR",
    949: "TRY",
    826: "GBP",
    860: "UZS",
}


def _round(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


def _code(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _kyiv_iso(ts: int) -> str | None:
    try:
        return datetime.fromtimestamp(ts, KYIV).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):  # pragma: no cover
        return None


def normalize_entry(entry) -> dict | None:
    """Офіційний CurrencyInfo -> рядок знімка; None — не офіційний запис.

    Пермісивне читання: відсутні rateBuy/rateSell (наприклад GBP-пари monobank
    віддає лише через rateCross) залишаються None, але запис без жодного курсу
    або без числових currencyCodeA/B (приватівська форма) відкидається.
    """
    if not isinstance(entry, dict):
        return None
    code_a = _code(entry.get("currencyCodeA"))
    code_b = _code(entry.get("currencyCodeB"))
    if code_a is None or code_b is None:
        return None  # приватівська форма (cCode/cName/...) — ігноруємо
    buy = _round(entry.get("rateBuy"))
    sell = _round(entry.get("rateSell"))
    cross = _round(entry.get("rateCross"))
    if buy is None and sell is None and cross is None:
        return None  # без жодного курсу — тихих null не виводимо
    alpha_a = CURRENCY_ALPHA.get(code_a)
    alpha_b = CURRENCY_ALPHA.get(code_b)
    date = _code(entry.get("date"))
    row = {
        "currencyCodeA": code_a,
        "currencyCodeB": code_b,
        "currencyA": alpha_a,
        "currencyB": alpha_b,
        "pair": "%s/%s" % (alpha_a or code_a, alpha_b or code_b),
        "date": date,
        "dateIso": _kyiv_iso(date) if date is not None else None,
        "rateBuy": buy,
        "rateSell": sell,
    }
    if cross is not None:
        row["rateCross"] = cross
    return row


def nbu_by_day(raw: list, code: int) -> dict[str, str]:
    """Відповідь НБУ -> {YYYY-MM-DD: гривень за одиницю}; незрозумілі рядки пропускає."""
    rates = {}
    for row in raw:
        if not isinstance(row, dict) or row.get("r030") != code:
            continue
        # rate буває за 100 одиниць, rate_per_unit — завжди за одну.
        rate = positive_rate(row.get("rate_per_unit"))
        try:
            day = datetime.strptime(str(row.get("exchangedate")), "%d.%m.%Y")
        except ValueError:
            continue
        if rate is not None:
            rates[day.strftime("%Y-%m-%d")] = str(rate)
    return rates


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="get_currency_rates",
        title="Курси валют monobank",
        description=(
            "Отримати поточні курси валюти monobank (публічний ендпоінт "
            "/bank/currency, без авторизації): пари у форматі офіційного "
            "CurrencyInfo — currencyCodeA/currencyCodeB (ISO 4217: 840 долар, "
            "978 євро) з alpha-мітками та міткою пари 'USD/UAH', rateBuy/"
            "rateSell, rateCross (коли є), date у unix-секундах + ISO по "
            "Europe/Kyiv. Знімок зберігається в локальний кеш і "
            "використовується read_cache та analyze_spending для конвертації "
            "сум у гривні (amountUah). Використовуй перед аналізом видатків "
            "в іноземній валюті, щоб конвертація спиралася на свіжий курс, а "
            "не на застарілий знімок."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    async def get_currency_rates() -> str:
        try:
            raw = await client.get_currency_rates()
        except SafeError as exc:
            raise ToolError(str(exc)) from None
        rates = []
        for entry in raw:
            row = normalize_entry(entry)
            if row is not None:
                rates.append(row)
        CacheStore(config.cache_dir).save_currency_rates(rates)
        return to_json({
            "rates": rates,
            "ignoredEntries": len(raw) - len(rates),
            "note": (
                "Курси заокруглені до 4 знаків; записи неофіційної форми "
                "проігноровані; знімок збережено в кеш для конвертації сум у "
                "read_cache/analyze_spending."
            ),
        })
