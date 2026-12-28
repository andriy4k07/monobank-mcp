"""Інструменти analyze_counterparties, find_recurring і compare_months."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from statistics import median
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient
from monobank_mcp.config import Config
from monobank_mcp.ledger import DAY, TRANSFER_MCC, load_entries
from monobank_mcp.tools.analytics import group_key
from monobank_mcp.tools.cache import _select_accounts
from monobank_mcp.tools.common import (
    KYIV, convert_to, parse_period, rate_lookup, to_json, to_units,
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_ACCOUNTS = Field(description="'all' (по замовчуванню) або id рахунків через кому")

# Службовий початок опису переказу: "Від: Іван П." і "Переказ: Іван П." — одна людина.
_TRANSFER_PREFIX_RE = re.compile(r"^(від|кому|переказ|для)\s*:\s*", re.IGNORECASE)

# (назва, мін. і макс. діб між платежами, найменше платежів)
_PERIODS = (("monthly", 26, 35, 3), ("yearly", 350, 380, 2))
# Частка інтервалів, що мають вкластися в період (один пропуск не заважає).
_REGULAR_SHARE = 0.75

# Транзакція нетипова, якщо в стільки разів більша за медіану своєї категорії.
_UNUSUAL_RATIO = 3
_UNUSUAL_MIN_SAMPLES = 5


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, KYIV).strftime("%Y-%m-%d")


def _month_start(index: int) -> int:
    """Початок місяця за Києвом; index = рік * 12 + місяць - 1."""
    return int(datetime(index // 12, index % 12 + 1, 1, tzinfo=KYIV).timestamp())


def _period_of(times: list[int]) -> str | None:
    gaps = [(b - a) / DAY for a, b in zip(times, times[1:])]
    for name, lo, hi, min_count in _PERIODS:
        regular = sum(lo <= gap <= hi for gap in gaps)
        if len(times) >= min_count and regular >= _REGULAR_SHARE * len(gaps):
            return name
    return None


def _price(entry) -> tuple[int, int | None]:
    """Ціна у валюті операції: не залежить від курсу, як сума в гривні."""
    record = entry.record
    if isinstance(record.get("operationAmount"), int):
        return abs(record["operationAmount"]), record.get("currencyCode")
    return abs(record["amount"]), entry.currency


def _series(entries: list) -> list[tuple[str, list]]:
    """Регулярні серії одного продавця: усі платежі разом або, якщо підписок
    кілька (Apple, Google), окремо за кожною ціною."""
    period = _period_of([e.record["time"] for e in entries])
    if period:
        return [(period, entries)]
    by_price = defaultdict(list)
    for entry in entries:
        by_price[_price(entry)].append(entry)
    found = ((_period_of([e.record["time"] for e in g]), g) for g in by_price.values())
    return [(period, group) for period, group in found if period]


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="analyze_counterparties",
        title="Кому й від кого перекази",
        description=(
            "Порахувати з локального кешу, скільки переказано кожному "
            "контрагенту (sent) та отримано від нього (received), у гривнях. "
            "Контрагент — counterName (його банк дає не завжди), інакше ім'я з "
            "опису переказу. Покупки та перекази між власними рахунками не "
            "входять. Тезки з однаковим іменем зливаються. Імена не маскуються."
        ),
        annotations=_READ_ONLY,
    )
    async def analyze_counterparties(
        since: Annotated[str | int | None, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди/мілісекунди"
        ))] = None,
        until: Annotated[str | int | None, Field(description="Кінець періоду (включно)")] = None,
        query: Annotated[str | None, Field(description=(
            "Частина імені, щоб знайти конкретну людину чи компанію"
        ))] = None,
        top: Annotated[int, Field(ge=1, le=100, description=(
            "Скільки контрагентів повернути (по замовчуванню 20)"
        ))] = 20,
        accounts: Annotated[str, _ACCOUNTS] = "all",
    ) -> str:
        try:
            since_ts, until_ts = parse_period(since, until, int(client.now()))
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())
        needle = (query or "").casefold()
        people: dict[str, dict] = {}
        skipped = 0
        # Новіші перші в межах рахунку: name лишається з найсвіжішого запису.
        for entry in load_entries(store, _select_accounts(store, accounts), since_ts, until_ts):
            record = entry.record
            if entry.own_transfer:
                continue
            if not record.get("counterName") and record.get("mcc") not in TRANSFER_MCC:
                continue
            name = _TRANSFER_PREFIX_RE.sub(
                "", str(record.get("counterName") or record.get("description") or "—").strip()
            )
            if needle not in name.casefold():
                continue
            value = convert_to(to_units(record.get("amount")), entry.currency, lookup)
            if value is None:
                skipped += 1
                continue
            person = people.setdefault(name.casefold(), {
                "name": name, "sent": 0.0, "received": 0.0, "count": 0, "last": 0,
            })
            person["received" if value > 0 else "sent"] += abs(value)
            person["count"] += 1
            person["last"] = max(person["last"], record["time"])
        ranked = sorted(
            people.values(), key=lambda p: p["sent"] + p["received"], reverse=True
        )
        return to_json({
            "currency": 980,
            "totalCounterparties": len(ranked),
            "transactionsSkippedNoRate": skipped,
            "top": [
                {
                    "name": p["name"],
                    "sent": round(p["sent"], 2),
                    "received": round(p["received"], 2),
                    "net": round(p["received"] - p["sent"], 2),
                    "count": p["count"],
                    "lastDate": _day(p["last"]),
                }
                for p in ranked[:top]
            ],
        })

    @mcp.tool(
        name="find_recurring",
        title="Підписки та регулярні платежі",
        description=(
            "Знайти в локальному кеші щомісячні (від 3 платежів) та щорічні "
            "(від 2) списання: ціна, остання зміна ціни, дата наступного "
            "платежу, вартість на місяць у гривнях. Ціна порівнюється у валюті "
            "операції, тому коливання курсу не вважається подорожчанням. "
            "Висновок зроблено лише з дат і сум: це може бути й оренда чи "
            "комуналка, а не лише підписка."
        ),
        annotations=_READ_ONLY,
    )
    async def find_recurring(
        include_inactive: Annotated[bool, Field(description=(
            "True — показати й ті, що вже припинилися"
        ))] = False,
        accounts: Annotated[str, _ACCOUNTS] = "all",
    ) -> str:
        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())
        now_ts = int(client.now())
        merchants = defaultdict(list)
        for entry in load_entries(store, _select_accounts(store, accounts)):
            if not entry.own_transfer and (entry.record.get("amount") or 0) < 0:
                name = str(entry.record.get("description") or "").strip()
                merchants[name.casefold()].append(entry)
        rows = []
        for entries in merchants.values():
            entries.sort(key=lambda e: e.record["time"])
            for period, group in _series(entries):
                days, months = (365, 12) if period == "yearly" else (30, 1)
                last = group[-1]
                last_ts = last.record["time"]
                active = now_ts - last_ts <= 1.5 * days * DAY
                if not active and not include_inactive:
                    continue
                price, code = _price(last)
                changed = next(
                    (i for i in range(len(group) - 1, 0, -1)
                     if _price(group[i - 1]) != (price, code)), None
                )
                value = convert_to(to_units(abs(last.record["amount"])), last.currency, lookup)
                rows.append({
                    "merchant": last.record.get("description"),
                    "category": last.category,
                    "period": period,
                    "payments": len(group),
                    "price": to_units(price),
                    "currencyCode": code,
                    "previousPrice": (
                        to_units(_price(group[changed - 1])[0]) if changed else None
                    ),
                    "priceChangedAt": (
                        _day(group[changed].record["time"]) if changed else None
                    ),
                    "firstDate": _day(group[0].record["time"]),
                    "lastDate": _day(last_ts),
                    "nextExpected": _day(last_ts + days * DAY) if active else None,
                    "active": active,
                    "monthlyUah": None if value is None else round(value / months, 2),
                })
        rows.sort(key=lambda r: r["monthlyUah"] or 0, reverse=True)
        return to_json({
            "monthlyTotalUah": round(
                sum(r["monthlyUah"] or 0 for r in rows if r["active"]), 2
            ),
            "recurring": rows,
        })

    @mcp.tool(
        name="compare_months",
        title="Порівняти місяць із попередніми",
        description=(
            "Порівняти витрати місяця (за Києвом) із середнім за попередні "
            "місяці за даними локального кешу: зміна за кожною групою та "
            "нетипово великі транзакції (утричі більші за медіану своєї "
            "категорії). Незавершений місяць порівнюється з такою самою "
            "кількістю днів у попередніх. Місяці, яких кеш не покриває від "
            "початку, у середнє не входять. Суми витрат — додатні, у гривнях; "
            "перекази між власними рахунками не враховуються."
        ),
        annotations=_READ_ONLY,
    )
    async def compare_months(
        month: Annotated[str | None, Field(
            pattern=r"^20\d\d-(0[1-9]|1[0-2])$",
            description="Місяць YYYY-MM (по замовчуванню — поточний)",
        )] = None,
        baseline_months: Annotated[int, Field(ge=1, le=12, description=(
            "Зі скількома попередніми місяцями порівнювати (по замовчуванню 3)"
        ))] = 3,
        group_by: Annotated[Literal["category", "merchant"], Field(description=(
            "Групування: 'category' (по замовчуванню) або 'merchant'"
        ))] = "category",
        top: Annotated[int, Field(ge=1, le=100, description=(
            "Скільки груп із найбільшою зміною повернути (по замовчуванню 15)"
        ))] = 15,
        accounts: Annotated[str, _ACCOUNTS] = "all",
    ) -> str:
        now_ts = int(client.now())
        month = month or _day(now_ts)[:7]
        target = int(month[:4]) * 12 + int(month[5:]) - 1
        start, end = _month_start(target), _month_start(target + 1)
        if start > now_ts:
            raise ToolError("month у майбутньому")
        elapsed = min(now_ts + 1, end) - start
        incomplete = now_ts < end

        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())
        selected = _select_accounts(store, accounts)
        stats = store.stats()
        oldest = min(
            (stats[a]["oldest"] for a in selected if stats[a]["oldest"] is not None),
            default=now_ts,
        )
        # {місяць: [початок, кінець)} — лише місяці, які кеш покриває від початку.
        spans = {target: (start, start + elapsed)}
        for index in range(target - baseline_months, target):
            lo, hi = _month_start(index), _month_start(index + 1)
            if lo >= oldest:
                spans[index] = (lo, min(hi, lo + elapsed) if incomplete else hi)
        baseline = len(spans) - 1

        current: dict[str, float] = defaultdict(float)
        previous: dict[str, float] = defaultdict(float)
        samples = defaultdict(list)
        candidates = []
        skipped = 0
        for entry in load_entries(store, selected, _month_start(min(spans)), end - 1):
            if entry.own_transfer or (entry.record.get("amount") or 0) >= 0:
                continue
            ts = entry.record["time"]
            index = next((i for i, (lo, hi) in spans.items() if lo <= ts < hi), None)
            if index is None:
                continue
            value = convert_to(to_units(-entry.record["amount"]), entry.currency, lookup)
            if value is None:
                skipped += 1
                continue
            key = group_key(entry, group_by)
            if index == target:
                current[key] += value
                candidates.append((value, entry))
            else:
                previous[key] += value
                samples[entry.category].append(value)

        def compared(now_sum: float, before_sum: float) -> dict:
            average = before_sum / baseline if baseline else None
            return {
                "current": round(now_sum, 2),
                "average": None if average is None else round(average, 2),
                "change": None if average is None else round(now_sum - average, 2),
                "changePercent": (
                    round((now_sum / average - 1) * 100, 1) if average else None
                ),
            }

        groups = [
            {"group": key, **compared(current.get(key, 0), previous.get(key, 0))}
            for key in current.keys() | previous.keys()
        ]
        groups.sort(key=lambda g: (
            -abs(g["change"] if g["change"] is not None else g["current"]), g["group"]
        ))
        unusual = [
            {
                "date": _day(entry.record["time"]),
                "description": entry.record.get("description"),
                "category": entry.category,
                "amountUah": value,
                "categoryMedian": round(median(samples[entry.category]), 2),
            }
            for value, entry in sorted(candidates, key=lambda c: -c[0])
            if len(samples[entry.category]) >= _UNUSUAL_MIN_SAMPLES
            and value >= _UNUSUAL_RATIO * median(samples[entry.category])
        ]
        return to_json({
            "month": month,
            "incomplete": incomplete,
            "baselineMonths": [
                f"{i // 12}-{i % 12 + 1:02d}" for i in sorted(spans) if i != target
            ],
            "transactionsSkippedNoRate": skipped,
            "total": compared(sum(current.values()), sum(previous.values())),
            "groups": groups[:top],
            "unusual": unusual[:10],
        })
