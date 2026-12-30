"""Інструмент analyze_spending: агрегати витрат з локального кешу."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient
from monobank_mcp.config import Config
from monobank_mcp.ledger import Entry, is_refund, load_entries
from monobank_mcp.tools.cache import _select_accounts
from monobank_mcp.tools.common import (
    KYIV, UAH, Rates, bank_json, convert_to, load_rates, parse_period, to_units,
    to_uah,
)


def group_key(entry: Entry, group_by: str) -> str:
    record = entry.record
    if group_by == "category":
        return entry.category
    if group_by == "mcc":
        mcc = record.get("mcc")
        return str(mcc) if mcc is not None else "—"
    if group_by == "merchant":
        return (record.get("description") or "—").strip() or "—"
    ts = record.get("time")
    if not isinstance(ts, int):
        return "—"
    iso = datetime.fromtimestamp(ts, KYIV).strftime("%Y-%m-%d")
    return iso if group_by == "day" else iso[:7]


def spending(
    store: CacheStore, rates: Rates, selected: list[str],
    since_ts: int | None = None, until_ts: int | None = None,
    group_by: str = "category", top: int = 10, currency: int = 980,
    include_own_transfers: bool = False,
) -> dict:
    total_in = 0
    total_out = 0
    refunds = 0
    groups: dict[str, dict] = defaultdict(
        lambda: {"sum": 0, "count": 0}
    )
    skipped = 0
    own_transfers = 0
    possible = 0
    considered = 0
    estimated = 0

    for entry in load_entries(store, selected, since_ts, until_ts):
        if entry.own_transfer and not include_own_transfers:
            own_transfers += 1
            continue
        possible += entry.transfer == "possible"
        ts = entry.record.get("time")
        if currency == UAH:
            value, source = to_uah(entry.record, entry.currency, rates)
        else:
            value = convert_to(entry.record.get("amount"), entry.currency, rates.at(ts), currency)
            source = "rate" if value is not None else "none"
        if value is None:
            skipped += 1
            continue
        considered += 1
        estimated += source == "rate" and rates.is_estimate(ts, entry.currency, currency)
        if value > 0:
            total_in += value
            refunds += value if is_refund(entry.record) else 0
        elif value < 0:
            total_out += value
            key = group_key(entry, group_by)
            groups[key]["sum"] += value
            groups[key]["count"] += 1

    ranked = sorted(
        groups.items(), key=lambda kv: abs(kv[1]["sum"]), reverse=True
    )[:top]
    return {
        "currency": currency,
        "period": {"since": since_ts, "until": until_ts},
        "transactionsConsidered": considered,
        "transactionsSkippedNoRate": skipped,
        "transactionsAtLatestRate": estimated,
        "ownTransfersExcluded": own_transfers,
        "possibleOwnTransfers": possible,
        "totals": {
            "totalIn": to_units(total_in),
            "totalOut": to_units(total_out),
            "net": to_units(total_in + total_out),
        },
        "refunds": to_units(refunds),
        "groupBy": group_by,
        "top": [
            {
                "group": key,
                "count": entry["count"],
                "sum": to_units(entry["sum"]),
            }
            for key, entry in ranked
        ],
        "note": (
            "totalOut — від'ємна сума витрат; sum у групах теж від'ємні. "
            "Повернення й скасування покупок (refunds) теж входять у totalIn. possibleOwnTransfers > 0: сумнівні "
            "перекази між своїми (transferMatch='possible' у read_cache) пораховані "
            "як витрати/надходження — попроси користувача підтвердити. "
            "Власні перекази впізнаються, "
            "лише якщо обидва рахунки є в кеші. transactionsSkippedNoRate > 0: "
            "виклич get_currency_rates, а якщо не допомогло — "
            "crawl_transactions (невідома валюта рахунку). "
            "transactionsAtLatestRate — для цих операцій немає курсу НБУ на їхню "
            "дату, взято останній курс monobank; crawl_transactions дозавантажить."
        ),
    }


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="analyze_spending",
        title="Аналіз структури витрат",
        description=(
            "Порахувати структуру витрат із локального кешу (після "
            "crawl_transactions; без запитів до банку): загальні надходження "
            "totalIn та витрати totalOut за період since/until і топ-N груп "
            "витрат за group_by: 'category' (власні правила set_category_rule, "
            "інакше категорія за MCC), 'mcc' (сирий MCC-код), 'merchant' (опис транзакції), "
            "'day' (YYYY-MM-DD) або 'month' (YYYY-MM), обидва за Києвом. Суми — у одиницях "
            "валюти currency (980 гривня за замовчуванням; 840/978 — за "
            "курсом НБУ на дату операції, інакше останнім із get_currency_rates; без курсу "
            "іноземні суми не конвертуються і не враховуються). Від'ємні "
            "суми — витрати, додатні — надходження. Групи відсортовані за "
            "модулем суми, найбільші попереду. Перекази між власними рахунками "
            "не враховуються (include_own_transfers=true — врахувати)."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def analyze_spending(
        since: Annotated[str | int | None, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди/мілісекунди"
        ))] = None,
        until: Annotated[str | int | None, Field(description=(
            "Кінець періоду (включно)"
        ))] = None,
        group_by: Annotated[Literal[
            "category", "mcc", "merchant", "day", "month"
        ], Field(description=(
            "Групування: 'category' (по замовчуванню), 'mcc', 'merchant', "
            "'day' або 'month'"
        ))] = "category",
        top: Annotated[int, Field(ge=1, le=100, description=(
            "Скільки найбільших груп витрат повернути (по замовчуванню 10)"
        ))] = 10,
        currency: Annotated[int, Field(description=(
            "Валюта сум: 980 (гривня, по замовчуванню), 840 (долар) або "
            "978 (євро)"
        ))] = 980,
        accounts: Annotated[str, Field(description=(
            "'all' (по замовчуванню) або id рахунків через кому"
        ))] = "all",
        include_own_transfers: Annotated[bool, Field(description=(
            "True — рахувати й перекази між власними рахунками та банками"
        ))] = False,
    ) -> str:
        if currency not in (980, 840, 978):
            raise ToolError("currency має бути 980, 840 або 978")
        now_ts = int(client.now())
        try:
            since_ts, until_ts = parse_period(since, until, now_ts)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

        store = CacheStore(config.cache_dir)
        rates = load_rates(store)

        return bank_json(spending(
            store, rates, _select_accounts(store, accounts), since_ts, until_ts,
            group_by, top, currency, include_own_transfers,
        ))
