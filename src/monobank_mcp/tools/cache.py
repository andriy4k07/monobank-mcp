"""Інструмент read_cache: читання локального кешу без запитів до банку."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient
from monobank_mcp.config import Config
from monobank_mcp.tools.common import (
    parse_bound, parse_mcc_filter, rate_lookup, split_csv, to_json,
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


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="read_cache",
        title="Прочитати транзакції з локального кешу",
        description=(
            "Вибрати транзакції з локального кешу (після crawl_transactions) без "
            "жодного запиту до банку: фільтр за рахунками ('all' або id через "
            "кому), період since/until (YYYY-MM-DD, ISO 8601, unix-секунди), "
            "напрямок (income — надходження, expense — витрати, all — усі), MCC "
            "(одне число або список через кому), limit і sort ('time' — новіші "
            "перші, 'amount' — за модулем суми). Кожний рядок містить amountMinor "
            "(копійки валюти рахунку), amount (одиниці валюти) та amountUah з "
            "amountUnit='UAH' (гривні за останнім кешованим курсом "
            "get_currency_rates; без знімка — None). Каталог кешу — "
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
        since: Annotated[str | None, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди"
        ))] = None,
        until: Annotated[str | None, Field(description=(
            "Кінець періоду (включно)"
        ))] = None,
        direction: Annotated[str, Field(description=(
            "'all' (по замовчуванню), 'income' (додатні суми) або "
            "'expense' (від'ємні)"
        ))] = "all",
        mcc: Annotated[str | None, Field(description=(
            "Фільтр MCC: ціле число або список через кому (наприклад 5411,5812)"
        ))] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_READ_LIMIT, description=(
            f"Максимум рядків у відповіді (по замовчуванню {DEFAULT_READ_LIMIT})"
        ))] = DEFAULT_READ_LIMIT,
        sort: Annotated[str, Field(description=(
            "'time' — новіші перші (по замовчуванню), 'amount' — за модулем суми"
        ))] = "time",
    ) -> str:
        if direction not in ("all", "income", "expense"):
            raise ToolError("direction має бути 'all', 'income' або 'expense'")
        if sort not in ("time", "amount"):
            raise ToolError("sort має бути 'time' або 'amount'")
        now_ts = int(client.now())
        try:
            since_ts = parse_bound(since, "since", now_ts) if since else None
            until_ts = parse_bound(until, "until", now_ts) if until else None
            mcc_set = parse_mcc_filter(mcc)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if until_ts is not None and since_ts is not None and until_ts < since_ts:
            raise ToolError("until раніше за since")

        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())
        rows: list[dict] = []
        for account in _select_accounts(store, accounts):
            currency = store.account_currency(account) or 980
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
                if direction == "income" and not (
                    isinstance(amount, (int, float)) and amount > 0
                ):
                    continue
                if direction == "expense" and not (
                    isinstance(amount, (int, float)) and amount < 0
                ):
                    continue
                if mcc_set is not None and record.get("mcc") not in mcc_set:
                    continue
                rows.append(project_transaction(record, account, currency, lookup))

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
        return to_json({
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
            "час останнього crawl_transactions, дату оновлення мети та ознаку "
            "застарівання (старше 24 годин — stale, свіжий день — fresh). "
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
        stats = store.stats()
        now_ts = int(client.now())
        stale_after = 86400
        accounts = {}
        for account, entry in stats["accounts"].items():
            last_crawl = entry.get("lastCrawl")
            age = None
            if last_crawl:
                try:
                    from datetime import datetime, timezone
                    dt = datetime.strptime(last_crawl, "%Y-%m-%dT%H:%M:%SZ").replace(
                        tzinfo=timezone.utc
                    )
                    age = now_ts - int(dt.timestamp())
                except ValueError:
                    age = None
            merged = dict(entry)
            merged["lastCrawlAgeSeconds"] = age
            merged["stale"] = None if age is None else age > stale_after
            accounts[account] = merged
        return to_json({
            "cacheDir": stats["cacheDir"],
            "exportDir": config.export_dir,
            "fixturesMode": bool(config.fixtures_dir),
            "accounts": accounts,
            "empty": not accounts,
            "updated": stats.get("updated"),
        })
