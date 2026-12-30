"""Інструмент read_cache: читання локального кешу без запитів до банку."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient
from monobank_mcp.config import Config
from monobank_mcp.ledger import load_entries
from monobank_mcp.tools.common import (
    bank_json, parse_mcc_filter, parse_period, load_rates, split_csv, to_json,
    project_transaction,
)

DEFAULT_READ_LIMIT = 100
MAX_READ_LIMIT = 5000


def _select_accounts(store: CacheStore, accounts: str) -> list[str]:
    known = store.iter_accounts()
    if accounts.strip().lower() in ("", "all"):
        return known
    requested = split_csv(accounts)
    missing = [a for a in requested if a not in known]
    if missing:
        raise ToolError(
            "У кеші немає рахунків: " + ", ".join(missing)
            + ". Спершу виклич crawl_transactions."
        )
    return requested


def account_status(store: CacheStore, now_ts: int) -> dict[str, dict]:
    """store.stats() з віком останнього crawl та ознакою stale (старше доби)."""
    accounts = {}
    for account, entry in store.stats().items():
        last_crawl = entry.get("lastCrawl")
        age = None
        if last_crawl:
            try:
                age = now_ts - int(datetime.fromisoformat(last_crawl).timestamp())
            except ValueError:
                age = None
        accounts[account] = {
            **entry,
            "lastCrawlAgeSeconds": age,
            "stale": None if age is None else age > 86400,
        }
    return accounts


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="read_cache",
        title="Прочитати транзакції з локального кешу",
        description=(
            "Вибрати транзакції з локального кешу (після crawl_transactions) без "
            "жодного запиту до банку: фільтр за рахунками ('all' або id через "
            "кому), період since/until (YYYY-MM-DD, ISO 8601, unix-секунди), "
            "напрямок (income — надходження, expense — витрати, all — усі), MCC "
            "(одне число або список через кому), query — текст в описі, limit і sort ('time' — новіші "
            "перші, 'amount' — за модулем суми). Кожний рядок містить amountMinor "
            "(копійки валюти рахунку), amount (одиниці валюти) та amountUah з "
            "amountUnit='UAH' (для гривневих операцій на валютному рахунку — фактичне "
            "списання з запису банку, rateSource='operation'; інакше гривні за курсом НБУ на дату "
            "операції, де його немає — за останнім "
            "курсом get_currency_rates; без знімка — None), category (з урахуванням "
            "власних правил), ownTransfer (переказ між своїми рахунками) та transferMatch "
            "('iban', 'pair', 'possible' — сумнівний, не виключається, або None). Каталог кешу — "
            "MONOBANK_CACHE_DIR."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def read_cache(
        accounts: Annotated[str, Field(description=(
            "'all' (по замовчуванню) або id рахунків через кому"
        ))] = "all",
        since: Annotated[str | int | None, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди/мілісекунди"
        ))] = None,
        until: Annotated[str | int | None, Field(description=(
            "Кінець періоду (включно)"
        ))] = None,
        direction: Annotated[Literal["all", "income", "expense"], Field(description=(
            "'all' (по замовчуванню), 'income' (додатні суми) або "
            "'expense' (від'ємні)"
        ))] = "all",
        mcc: Annotated[str | None, Field(description=(
            "Фільтр MCC: ціле число або список через кому (наприклад 5411,5812)"
        ))] = None,
        query: Annotated[str | None, Field(description=(
            "Текст, що входить в опис транзакції (без урахування регістру)"
        ))] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_READ_LIMIT, description=(
            f"Максимум рядків у відповіді (по замовчуванню {DEFAULT_READ_LIMIT})"
        ))] = DEFAULT_READ_LIMIT,
        sort: Annotated[Literal["time", "amount"], Field(description=(
            "'time' — новіші перші (по замовчуванню), 'amount' — за модулем суми"
        ))] = "time",
    ) -> str:
        now_ts = int(client.now())
        try:
            since_ts, until_ts = parse_period(since, until, now_ts)
            mcc_set = parse_mcc_filter(mcc)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

        store = CacheStore(config.cache_dir)
        rates = load_rates(store)
        rows: list[dict] = []
        needle = (query or "").casefold()
        for entry in load_entries(store, _select_accounts(store, accounts), since_ts, until_ts):
            record = entry.record
            amount = record.get("amount") or 0
            if direction == "income" and amount <= 0:
                continue
            if direction == "expense" and amount >= 0:
                continue
            if mcc_set is not None and record.get("mcc") not in mcc_set:
                continue
            if needle not in str(record.get("description") or "").casefold():
                continue
            row = project_transaction(
                record, entry.account, entry.currency, rates, entry.category
            )
            row["ownTransfer"] = entry.own_transfer
            row["transferMatch"] = entry.transfer
            rows.append(row)

        if sort == "time":
            rows.sort(key=lambda r: (r.get("time") or 0), reverse=True)
        else:
            rows.sort(
                key=lambda r: abs(
                    r.get("amountUah")
                    if r.get("amountUah") is not None
                    else (r.get("amount") or 0)
                ),
                reverse=True,
            )
        total = len(rows)
        return bank_json({
            "count": min(total, limit),
            "totalMatched": total,
            "rows": rows[:limit],
        })

    @mcp.tool(
        name="cache_status",
        title="Стан локального кешу",
        description=(
            "Показати стан локального кешу транзакцій: каталог (MONOBANK_CACHE_DIR), "
            "кількість записів на рахунок, час найстарішого/найновішого запису, "
            "час останнього crawl_transactions, stopReason ('error:<code>' — "
            "краул обірвався, рахунок неповний, повтори crawl_transactions) "
            "та syncedTo (до якого моменту вся "
            "історія завантажена; null — ще не вся; прогалини не враховує), "
            "gaps (проміжки всередині історії, які банк не підтвердив; повторний "
            "crawl_transactions пробує їх знову) та ознаки застарівання: булеве "
            "stale (true — останній crawl старший за 24 години, null — краулу ще "
            "не було) і вік останнього оновлення lastCrawlAgeSeconds у секундах. "
            "Використовуй перед read_cache/analyze_spending, щоб зрозуміти, чи "
            "варто спочатку оновити історію через crawl_transactions."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def cache_status() -> str:
        store = CacheStore(config.cache_dir)
        accounts = account_status(store, int(client.now()))
        return to_json({
            "cacheDir": store.cache_dir,
            "exportDir": config.export_dir,
            "fixturesMode": bool(config.fixtures_dir),
            "accounts": accounts,
            "empty": not accounts,
            "updated": max(
                (a["lastCrawl"] for a in accounts.values() if a["lastCrawl"]), default=None
            ),
        })
