"""Інструменти analyze_counterparties, find_recurring, compare_months і
get_financial_summary."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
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
from monobank_mcp.tools.analytics import group_key, spending
from monobank_mcp.tools.cache import _select_accounts, account_status
from monobank_mcp.tools.common import (
    KYIV, Rates, bank_json, convert_to, load_rates, parse_period, round_minor,
    to_units,
)

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
_MONTH = Field(
    pattern=r"^20\d\d-(0[1-9]|1[0-2])$",
    description="Місяць YYYY-MM (по замовчуванню — поточний)",
)
_ACCOUNTS = Field(description="'all' (по замовчуванню) або id рахунків через кому")

# Службовий початок опису переказу: "Від: Іван П." і "Переказ: Іван П." — одна людина.
_TRANSFER_PREFIX_RE = re.compile(r"^(від|кому|переказ|для)\s*:\s*", re.IGNORECASE)

# (назва, мін. і макс. діб між платежами, найменше платежів)
_PERIODS = (("monthly", 26, 35, 3), ("yearly", 350, 380, 2))
# Частка інтервалів, що мають вкластися в період. У серії, коротшій за
# _LONG_SERIES_GAPS, дозволено один збій, і лише пропуск платежу (подвійний
# період): інакше кілька випадкових покупок виглядали б підпискою (F8).
_REGULAR_SHARE = 0.75
_LONG_SERIES_GAPS = 4

# Транзакція нетипова, якщо в стільки разів більша за медіану своєї категорії.
_UNUSUAL_RATIO = 3
_UNUSUAL_MIN_SAMPLES = 5
# Стисла відповідь для локальної LLM.
_SUMMARY_TOP = 5


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, KYIV).strftime("%Y-%m-%d")


def _month_start(index: int) -> int:
    """Початок місяця за Києвом; index = рік * 12 + місяць - 1."""
    return int(datetime(index // 12, index % 12 + 1, 1, tzinfo=KYIV).timestamp())


def _period_of(times: list[int]) -> str | None:
    gaps = [(b - a) / DAY for a, b in zip(times, times[1:])]
    for name, lo, hi, min_count in _PERIODS:
        if len(times) < min_count:
            continue
        broken = [gap for gap in gaps if not lo <= gap <= hi]
        if len(gaps) >= _LONG_SERIES_GAPS:
            regular = len(broken) <= (1 - _REGULAR_SHARE) * len(gaps)
        else:
            regular = not broken or (
                len(broken) == 1 < len(gaps) and 2 * lo <= broken[0] <= 2 * hi
            )
        if regular:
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


def recurring(
    store: CacheStore, rates: Rates, selected: list[str], now_ts: int,
    include_inactive: bool = False,
) -> dict:
    merchants = defaultdict(list)
    for entry in load_entries(store, selected):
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
            value = convert_to(abs(last.record["amount"]), last.currency, rates.latest)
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
                "monthlyUah": (
                    None if value is None
                    else to_units(round_minor(Decimal(value) / months))
                ),
            })
    rows.sort(key=lambda r: r["monthlyUah"] or 0, reverse=True)
    return {
        "monthlyTotalUah": to_units(
            sum(round((r["monthlyUah"] or 0) * 100) for r in rows if r["active"])
        ),
        "recurring": rows,
    }


def compare(
    store: CacheStore, rates: Rates, selected: list[str], now_ts: int,
    month: str | None = None, baseline_months: int = 3,
    group_by: str = "category", top: int = 15,
) -> dict:
    month = month or _day(now_ts)[:7]
    target = int(month[:4]) * 12 + int(month[5:]) - 1
    start, end = _month_start(target), _month_start(target + 1)
    if start > now_ts:
        raise ToolError("month у майбутньому")
    elapsed = min(now_ts + 1, end) - start
    incomplete = now_ts < end

    stats = store.stats()
    # D-6: рахунок із незавершеною історією (syncedTo=null) звужує baseline до
    # завантаженого, інакше його недочитані місяці занижують середнє. У повністю
    # завантаженого нуль до першої операції справжній — він не звужує.
    known = [stats[a] for a in selected if stats[a]["oldest"] is not None]
    oldest = max(
        [min((s["oldest"] for s in known), default=now_ts)]
        + [s["oldest"] for s in known if s["syncedTo"] is None]
    )
    # {місяць: [початок, кінець)} — лише місяці, які кеш покриває від початку.
    spans = {target: (start, start + elapsed)}
    for index in range(target - baseline_months, target):
        lo, hi = _month_start(index), _month_start(index + 1)
        if lo >= oldest:
            spans[index] = (lo, min(hi, lo + elapsed) if incomplete else hi)
    baseline = len(spans) - 1

    current: dict[str, int] = defaultdict(int)
    previous: dict[str, int] = defaultdict(int)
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
        value = convert_to(-entry.record["amount"], entry.currency, rates.at(ts))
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

    def compared(now_sum: int, before_sum: int) -> dict:
        average = round_minor(Decimal(before_sum) / baseline) if baseline else None
        return {
            "current": to_units(now_sum),
            "average": to_units(average),
            "change": None if average is None else to_units(now_sum - average),
            "changePercent": (
                round((now_sum * baseline / before_sum - 1) * 100, 1)
                if baseline and before_sum else None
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
            "amountUah": to_units(value),
            "categoryMedian": to_units(
                round_minor(Decimal(str(median(samples[entry.category]))))
            ),
        }
        for value, entry in sorted(candidates, key=lambda c: -c[0])
        if len(samples[entry.category]) >= _UNUSUAL_MIN_SAMPLES
        and value >= _UNUSUAL_RATIO * median(samples[entry.category])
    ]
    return {
        "month": month,
        "incomplete": incomplete,
        "baselineMonths": [
            f"{i // 12}-{i % 12 + 1:02d}" for i in sorted(spans) if i != target
        ],
        "transactionsSkippedNoRate": skipped,
        "total": compared(sum(current.values()), sum(previous.values())),
        "groups": groups[:top],
        "unusual": unusual[:10],
    }


def _data_quality(
    store: CacheStore, selected: list[str], now_ts: int, lo: int, hi: int
) -> dict:
    """Повнота кешу для періоду [lo, hi): до чого синхронізовано, застарілі
    рахунки та прогалини, що його перетинають."""
    status = account_status(store, now_ts)
    synced = [status[a].get("syncedTo") for a in selected]
    gaps = [
        {"account": a, "dateFrom": g["dateFrom"], "dateTo": g["dateTo"]}
        for a in selected
        for g in status[a].get("gaps") or []
        if g["dateFrom"] < hi and g["dateTo"] > lo
    ]
    stale = [a for a in selected if status[a]["stale"]]
    synced_to = None if not synced or None in synced else min(synced)
    warnings = []
    if not selected:
        warnings.append("Кеш порожній: виклич crawl_transactions.")
    elif synced_to is None:
        warnings.append("Історія завантажена не повністю: виклич crawl_transactions.")
    if stale:
        warnings.append("Кеш застарів (понад добу): виклич crawl_transactions.")
    if any((status[a]["stopReason"] or "").startswith("error:") for a in selected):
        warnings.append("Останнє оновлення обірвалося: повтори crawl_transactions.")
    if gaps:
        warnings.append(
            "Є прогалини в історії, суми можуть бути неповними: повтори crawl_transactions."
        )
    return {
        "syncedTo": synced_to, "staleAccounts": stale, "gaps": gaps, "warnings": warnings,
    }


def summary(
    store: CacheStore, rates: Rates, selected: list[str], now_ts: int,
    month: str | None = None,
) -> dict:
    month = month or _day(now_ts)[:7]
    compared = compare(store, rates, selected, now_ts, month, top=_SUMMARY_TOP)
    target = int(month[:4]) * 12 + int(month[5:]) - 1
    start, end = _month_start(target), _month_start(target + 1)
    spent = spending(store, rates, selected, start, end - 1, top=_SUMMARY_TOP)
    regular = recurring(store, rates, selected, now_ts)

    totals = spent["totals"]
    income = round(totals["totalIn"] - spent["refunds"], 2)
    expenses = abs(totals["totalOut"])
    data = _data_quality(store, selected, now_ts, _month_start(target - 3), end)
    if spent["transactionsSkippedNoRate"] or compared["transactionsSkippedNoRate"]:
        data["warnings"].append(
            "Частина операцій без курсу не порахована: виклич get_currency_rates."
        )
    if spent["transactionsAtLatestRate"]:
        data["warnings"].append(
            "Для частини операцій немає курсу НБУ на їхню дату, взято останній курс "
            "monobank: виклич crawl_transactions."
        )
    has_baseline = bool(compared["baselineMonths"])
    if selected and not has_baseline:
        data["warnings"].append("У кеші немає попередніх місяців для порівняння.")
    return {
        "month": month,
        "incomplete": compared["incomplete"],
        "currency": 980,
        "income": income,
        "refunds": spent["refunds"],
        "expenses": expenses,
        "net": totals["net"],
        # Повернення за покупки минулих місяців можуть підняти net вище доходу.
        "savingsRatePercent": (
            min(round(totals["net"] / income * 100, 1), 100.0) if income else None
        ),
        "topCategories": [
            {
                "group": g["group"],
                "sum": abs(g["sum"]),
                "sharePercent": round(abs(g["sum"]) / expenses * 100, 1),
            }
            for g in spent["top"]
        ],
        "comparison": {
            "baselineMonths": compared["baselineMonths"],
            "total": compared["total"],
            "biggestChanges": compared["groups"][:3] if has_baseline else [],
        },
        "unusual": compared["unusual"][:5],
        "recurring": {
            "monthlyTotalUah": regular["monthlyTotalUah"],
            "count": len(regular["recurring"]),
            "top": [
                {k: r[k] for k in ("merchant", "period", "monthlyUah", "nextExpected")}
                for r in regular["recurring"][:_SUMMARY_TOP]
            ],
        },
        "ownTransfersExcluded": spent["ownTransfersExcluded"],
        "possibleOwnTransfers": spent["possibleOwnTransfers"],
        "transactionsSkippedNoRate": spent["transactionsSkippedNoRate"],
        "data": data,
        "note": (
            "refunds — повернення й скасування покупок: у income не входять, expenses на "
            "них не зменшено; net = income + refunds - expenses. recurring — "
            "стан на сьогодні, не лише за місяць. possibleOwnTransfers пораховані як "
            "витрати/надходження: попроси користувача підтвердити."
        ),
    }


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
        rates = load_rates(store)
        needle = (query or "").casefold()
        people: dict[str, dict] = {}
        skipped = 0
        # Новіші перші в межах рахунку: name лишається з найсвіжішого запису.
        for entry in load_entries(store, _select_accounts(store, accounts), since_ts, until_ts):
            record = entry.record
            if entry.own_transfer:
                continue
            if record.get("mcc") not in TRANSFER_MCC and (
                not record.get("counterName")
                # Списання без IBAN — покупка, навіть якщо банк назвав продавця.
                or (record.get("amount") or 0) < 0 and not record.get("counterIban")
            ):
                continue
            name = _TRANSFER_PREFIX_RE.sub(
                "", str(record.get("counterName") or record.get("description") or "—").strip()
            )
            if needle not in name.casefold():
                continue
            value = convert_to(
                record.get("amount"), entry.currency, rates.at(record["time"])
            )
            if value is None:
                skipped += 1
                continue
            person = people.setdefault(name.casefold(), {
                "name": name, "sent": 0, "received": 0, "count": 0, "last": 0,
            })
            person["received" if value > 0 else "sent"] += abs(value)
            person["count"] += 1
            person["last"] = max(person["last"], record["time"])
        ranked = sorted(
            people.values(), key=lambda p: p["sent"] + p["received"], reverse=True
        )
        return bank_json({
            "currency": 980,
            "totalCounterparties": len(ranked),
            "transactionsSkippedNoRate": skipped,
            "top": [
                {
                    "name": p["name"],
                    "sent": to_units(p["sent"]),
                    "received": to_units(p["received"]),
                    "net": to_units(p["received"] - p["sent"]),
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
        return bank_json(recurring(
            store, load_rates(store),
            _select_accounts(store, accounts), int(client.now()), include_inactive,
        ))

    @mcp.tool(
        name="compare_months",
        title="Порівняти місяць із попередніми",
        description=(
            "Порівняти витрати місяця (за Києвом) із середнім за попередні "
            "місяці за даними локального кешу: зміна за кожною групою та "
            "нетипово великі транзакції (утричі більші за медіану своєї "
            "категорії). Незавершений місяць порівнюється з такою самою "
            "кількістю днів у попередніх. Місяці, яких кеш не покриває від "
            "початку (зокрема недочитані в рахунку із syncedTo=null), у "
            "середнє не входять. Суми витрат — додатні, у гривнях; "
            "перекази між власними рахунками не враховуються."
        ),
        annotations=_READ_ONLY,
    )
    async def compare_months(
        month: Annotated[str | None, _MONTH] = None,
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
        store = CacheStore(config.cache_dir)
        return bank_json(compare(
            store, load_rates(store),
            _select_accounts(store, accounts), int(client.now()),
            month, baseline_months, group_by, top,
        ))

    @mcp.tool(
        name="get_financial_summary",
        title="Фінансовий підсумок місяця",
        description=(
            "Один виклик замість кількох: підсумок місяця за Києвом із локального "
            "кешу — надходження, повернення, витрати, net, частка "
            "заощаджень, топ-категорії, порівняння із середнім за 3 попередні "
            "місяці, нетипові платежі, регулярні платежі та повнота даних "
            "(data.warnings). Суми в гривнях, власні перекази не враховуються. "
            "Починай з нього; деталі — в analyze_spending, compare_months, "
            "find_recurring, read_cache."
        ),
        annotations=_READ_ONLY,
    )
    async def get_financial_summary(
        month: Annotated[str | None, _MONTH] = None,
        accounts: Annotated[str, _ACCOUNTS] = "all",
    ) -> str:
        store = CacheStore(config.cache_dir)
        return bank_json(summary(
            store, load_rates(store),
            _select_accounts(store, accounts), int(client.now()), month,
        ))
