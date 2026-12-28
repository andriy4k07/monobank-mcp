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
from monobank_mcp.tools.cache import _select_accounts
from monobank_mcp.tools.common import (
    KYIV, parse_bound, rate_lookup, convert_to, to_json,
)
from monobank_mcp.mcc import mcc_label


def _group_key(record: dict, group_by: str) -> str:
    if group_by == "category":
        return record.get("category") or mcc_label(record.get("mcc"))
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


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="analyze_spending",
        title="Аналіз структури витрат",
        description=(
            "Порахувати структуру витрат із локального кешу (після "
            "crawl_transactions; без запитів до банку): загальні надходження "
            "totalIn та витрати totalOut за період since/until і топ-N груп "
            "витрат за group_by: 'category' (категорія за MCC з україномовною "
            "міткою), 'mcc' (сирий MCC-код), 'merchant' (опис транзакції), "
            "'day' (YYYY-MM-DD) або 'month' (YYYY-MM), обидва за Києвом. Суми — у одиницях "
            "валюти currency (980 гривня за замовчуванням; 840/978 — за "
            "останнім кешованим курсом get_currency_rates, без знімка "
            "іноземні суми не конвертуються і не враховуються). Від'ємні "
            "суми — витрати, додатні — надходження. Групи відсортовані за "
            "модулем суми, найбільші попереду."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def analyze_spending(
        since: Annotated[str | None, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди"
        ))] = None,
        until: Annotated[str | None, Field(description=(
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
    ) -> str:
        if currency not in (980, 840, 978):
            raise ToolError("currency має бути 980, 840 або 978")
        now_ts = int(client.now())
        try:
            since_ts = parse_bound(since, "since", now_ts) if since else None
            until_ts = parse_bound(until, "until", now_ts) if until else None
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if until_ts is not None and since_ts is not None and until_ts < since_ts:
            raise ToolError("until раніше за since")

        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())

        total_in = 0.0
        total_out = 0.0
        groups: dict[str, dict] = defaultdict(
            lambda: {"sum": 0.0, "count": 0}
        )
        skipped = 0
        considered = 0

        for account in _select_accounts(store, accounts):
            account_currency = store.account_currency(account)
            for record in store.load_account(account):
                if not isinstance(record, dict):
                    continue
                ts = record.get("time")
                if isinstance(ts, int):
                    if since_ts is not None and ts < since_ts:
                        continue
                    if until_ts is not None and ts > until_ts:
                        continue
                amount = record.get("amount")
                if not isinstance(amount, (int, float)):
                    continue
                value = convert_to(amount / 100.0, account_currency, lookup, currency)
                if value is None:
                    skipped += 1
                    continue
                considered += 1
                if value > 0:
                    total_in += value
                elif value < 0:
                    total_out += value
                    key = _group_key(record, group_by)
                    groups[key]["sum"] += value
                    groups[key]["count"] += 1

        ranked = sorted(
            groups.items(), key=lambda kv: abs(kv[1]["sum"]), reverse=True
        )[:top]
        return to_json({
            "currency": currency,
            "period": {"since": since_ts, "until": until_ts},
            "transactionsConsidered": considered,
            "transactionsSkippedNoRate": skipped,
            "totals": {
                "totalIn": round(total_in, 2),
                "totalOut": round(total_out, 2),
                "net": round(total_in + total_out, 2),
            },
            "groupBy": group_by,
            "top": [
                {
                    "group": key,
                    "count": entry["count"],
                    "sum": round(entry["sum"], 2),
                }
                for key, entry in ranked
            ],
            "note": (
                "totalOut — від'ємна сума витрат; sum у групах теж від'ємні. "
                "Перекази між власними рахунками й банками та повернення теж "
                "входять у totalIn/totalOut. transactionsSkippedNoRate > 0: "
                "виклич get_currency_rates, а якщо не допомогло — "
                "crawl_transactions (невідома валюта рахунку)."
            ),
        })
