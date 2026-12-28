"""Спільні помічники інструментів: JSON, дати, конвертація копійок."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# Символи основних валют monobank.
CURRENCY_SYMBOLS = {980: "₴", 840: "$", 978: "€"}
UAH = 980

# Дати користувача й групування за днями/місяцями — за київським часом.
KYIV = ZoneInfo("Europe/Kyiv")


def to_json(obj) -> str:
    """Стабільний JSON для відповідей інструментів."""
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str, sort_keys=False)


def split_csv(value: str | None) -> list[str]:
    """'a, b ,, a' -> ['a','b'] (без повторів); None/порожнє -> []."""
    if not value:
        return []
    return list(dict.fromkeys(part.strip() for part in value.split(",") if part.strip()))


def parse_mcc_filter(value) -> set[int] | None:
    """Фільтр mcc: int або CSV int-ів; None/порожнє — без фільтра."""
    if value is None:
        return None
    if isinstance(value, int):
        return {value}
    parts = split_csv(str(value))
    if not parts:
        return None
    try:
        return {int(p) for p in parts}
    except ValueError:
        raise ValueError("mcc має бути цілим числом або списком чисел через кому") from None


# Unix-час у секундах перестане бути правдоподібним лише десь 5138 року:
# значення ≥ 10^11 можуть бути тільки мілісекундами.
_UNIX_MS_THRESHOLD = 10**11


def _from_unix(value: int | float) -> int:
    """Unix timestamp (секунди або мілісекунди) -> цілі секунди."""
    seconds = int(value)
    return seconds // 1000 if abs(seconds) >= _UNIX_MS_THRESHOLD else seconds


def parse_bound(value, boundary: str, now_ts: int) -> int:
    """М'яке розбираження межі періоду: unix-секунди (або мс) або ISO-дата/час.

    ISO 'YYYY-MM-DD' — доба за Києвом: для until/to_date її кінець (дата
    'по 31.10' означає включно 31.10), інакше початок. Naive datetime — Київ.
    Числові значення (int/float або рядок-цифри) — unix time; значення
    ≥ 10^11 вважається мілісекундами (monobank API віддає час і в мс).
    """
    if value is None:
        raise ValueError(f"{boundary}: значення обов'язкове")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _from_unix(value)
    text = str(value).strip()
    if not text:
        raise ValueError(f"{boundary}: значення обов'язкове")
    if text.lstrip("-").isdigit():
        return _from_unix(int(text))
    normalized = text.replace("Z", "+00:00")
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=KYIV)
            if boundary in ("until", "to_date"):
                day = day.replace(hour=23, minute=59, second=59)
            return int(day.timestamp())
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise ValueError(
            f"{boundary}: не розібрано дату '{value}' (формат: YYYY-MM-DD, "
            "ISO 8601 або unix-секунди)"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KYIV)
    return int(parsed.timestamp())


def parse_period(since, until, now_ts: int) -> tuple[int | None, int | None]:
    """Необов'язкові межі періоду since/until із перевіркою порядку."""
    since_ts = parse_bound(since, "since", now_ts) if since else None
    until_ts = parse_bound(until, "until", now_ts) if until else None
    if until_ts is not None and since_ts is not None and until_ts < since_ts:
        raise ValueError("until раніше за since")
    return since_ts, until_ts


def to_units(minor) -> float | None:
    """Копійки -> одиниці валюти (None, якщо значення немає)."""
    if isinstance(minor, bool) or not isinstance(minor, (int, float)):
        return None
    return round(minor / 100.0, 2)


def _positive_rate(value) -> float | None:
    """Додатне число-курс або None (bool не є курсом)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def rate_lookup(rates: list[dict]) -> dict[int, float]:
    """{currencyCode: курс до UAH} зі знімка /bank/currency (офіційна форма).

    Офіційний CurrencyInfo (перевірено живим запитом 2026-12):
    {currencyCodeA, currencyCodeB, date, rateBuy, rateSell, rateCross?}.
    Курс до гривні беремо з пар A/UAH (currencyCodeB == 980): спереду
    rateCross, інакше середнє rateBuy/rateSell, інакше один наявний бік
    (GBP-пари monobank віддає лише через rateCross). UAH завжди 1.0. Записи
    приватівської форми (cCode/cBuy/cSell/cRate) курсу не дають — мовчки
    ігноруються, тож конвертація без офіційного знімка повертає None,
    а не хибне значення.
    """
    lookup: dict[int, float] = {UAH: 1.0}
    for entry in rates:
        if not isinstance(entry, dict):
            continue
        code = entry.get("currencyCodeA")
        if isinstance(code, bool) or not isinstance(code, int):
            continue
        if entry.get("currencyCodeB") != UAH:
            continue  # курси до UAH дають лише пари A/UAH
        rate = _positive_rate(entry.get("rateCross"))
        if rate is None:
            buy = _positive_rate(entry.get("rateBuy"))
            sell = _positive_rate(entry.get("rateSell"))
            if buy is not None and sell is not None:
                rate = (buy + sell) / 2.0
            else:
                rate = buy if buy is not None else sell
        if rate is not None:
            lookup[code] = rate
    return lookup


def convert_to(amount, code: int | None, lookup: dict[int, float], target: int = UAH) -> float | None:
    """Сума у валюті `code` -> `target`; None, якщо валюта чи курс невідомі."""
    if amount is None:
        return None
    if code == target:
        return round(float(amount), 2)
    rate = lookup.get(code)
    if rate is None:
        return None
    if target == UAH:
        return round(float(amount) * rate, 2)
    base = lookup.get(target)  # через UAH-базу: USD->EUR = rate_usd / rate_eur
    if base is None or base == 0:
        return None
    return round(float(amount) * rate / base, 2)


def project_transaction(
    record: dict,
    account: str,
    account_currency: int | None,
    lookup: dict[int, float],
    category: str,
) -> dict:
    """Запис витягу -> рядок кешу з копіями в minor-одиницях та одиницях."""
    time_ts = record.get("time")
    row = {
        "id": record.get("id"),
        "account": account,
        "time": time_ts,
        "timeIso": (
            datetime.fromtimestamp(time_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if isinstance(time_ts, int)
            else None
        ),
        "description": record.get("description"),
        "mcc": record.get("mcc"),
        "category": category,
        "hold": record.get("hold"),
        "currencyCode": account_currency,
        "operationCurrencyCode": record.get("currencyCode"),
        "amountMinor": record.get("amount"),
        "amount": to_units(record.get("amount")),
        "operationAmountMinor": record.get("operationAmount"),
        "commissionMinor": record.get("commissionRate"),
        "cashbackMinor": record.get("cashbackAmount"),
    }
    row["amountUah"] = convert_to(row["amount"], account_currency, lookup)
    row["amountUnit"] = "UAH"
    return row
