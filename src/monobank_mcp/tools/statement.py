"""Інструмент get_statement: одне вікно виписки (<=31 доба, <=500 записів за замовчуванням)."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.client import MonobankClient, SafeError
from monobank_mcp.config import Config, STATEMENT_MAX_PERIOD_SECONDS
from monobank_mcp.cache import CacheStore
from monobank_mcp.tools.common import (
    parse_bound, rate_lookup, to_json, project_transaction,
)

# Допуск на 'to' у майбутньому: клієнт і сервер годинники не синхронізовані.
FUTURE_GRACE_SECONDS = 60


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="get_statement",
        title="Виписка за період (одне вікно)",
        description=(
            "Отримати транзакції одного рахунку за одне вікно не довше 31 доби "
            "(ліміт API monobank — довший період він відхиляє 400). Дати "
            "приймаються у форматі YYYY-MM-DD, повному ISO 8601 або unix-секундах; "
            "дата 'YYYY-MM-DD' для to_date означає включно кінець доби UTC. "
            "Дати в майбутньому відхиляються. Записи найновіші перші; "
            "якщо вікно влучило в ліміт записів (500 за замовчуванням, "
            "MONOBANK_PAGE_LIMIT), у відповіді "
            "possiblyTruncated=true і olderRangeEnd — час найстарішого запису: "
            "для продовження звернися до цього моменту або використай "
            "crawl_transactions, який нарізає 7-денні підвікна автоматично. "
            "Суми: amountMinor у копійках рахунку, amount у одиницях валюти, "
            "amountUah — у гривнях за кешованим курсом (офлайн-політ). "
            "Від'ємні суми — витрати, додатні — надходження (серед них "
            "перекази та повернення)."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    async def get_statement(
        account: Annotated[str, Field(description=(
            "Ідентифікатор рахунку з get_client_info (поле id)"
        ))],
        from_date: Annotated[str, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди"
        ))],
        to_date: Annotated[str, Field(description=(
            "Кінець періоду: YYYY-MM-DD (включно з добу), ISO 8601 або "
            "unix-секунди; не пізніше поточного моменту"
        ))],
    ) -> str:
        now_ts = int(client.now())
        try:
            from_ts = parse_bound(from_date, "from_date", now_ts)
            to_ts = parse_bound(to_date, "to_date", now_ts)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if to_ts <= from_ts:
            raise ToolError(
                f"to_date ({to_ts}) має бути пізніше за from_date ({from_ts})"
            )
        if to_ts > now_ts + FUTURE_GRACE_SECONDS:
            raise ToolError(
                "to_date у майбутньому: monobank не віддає майбутні транзакції, "
                "обмежте період поточним моментом"
            )
        if to_ts - from_ts > STATEMENT_MAX_PERIOD_SECONDS:
            raise ToolError(
                "Період довший за 31 доба — monobank відповість 400. "
                "Розбий запит на вікна <=31 доби (краше — через "
                "crawl_transactions)."
            )
        try:
            items = await client.get_statement(account, from_ts, to_ts)
        except SafeError as exc:
            raise ToolError(str(exc)) from None

        lookup = rate_lookup(CacheStore(config.cache_dir).load_currency_rates())
        account_currency = 980  # без client-info не знаємо — оцінка в гривні
        rows = [project_transaction(item, account, account_currency, lookup) for item in items]
        truncated = len(items) >= config.page_limit
        oldest = min(
            (i["time"] for i in items if isinstance(i, dict) and isinstance(i.get("time"), int)),
            default=None,
        )
        return to_json({
            "account": account,
            "from": from_ts,
            "to": to_ts,
            "count": len(rows),
            "possiblyTruncated": truncated,
            "olderRangeEnd": oldest if truncated and oldest and oldest > from_ts else None,
            "items": rows,
            "note": (
                "Див. docs: для історичних періодів використовуй "
                "crawl_transactions — він керує вікнами та дедуплікацією сам."
            ),
        })
