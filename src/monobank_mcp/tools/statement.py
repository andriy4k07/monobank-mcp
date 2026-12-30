"""Інструмент get_statement: одне вікно виписки (<=31 доба, <=500 записів за замовчуванням)."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.client import ACCOUNT_ID_RE, MonobankClient, SafeError
from monobank_mcp.config import Config, STATEMENT_MAX_PERIOD_SECONDS
from monobank_mcp.cache import CacheStore
from monobank_mcp.ledger import categorize
from monobank_mcp.tools.common import (
    bank_json, parse_bound, load_rates, project_transaction,
)


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="get_statement",
        title="Виписка за період (одне вікно)",
        description=(
            "Отримати транзакції одного рахунку за одне вікно не довше 31 доби "
            "(жорстка межа monobank — 31 доба + 1 година; довший період банк "
            "відхиляє 400). Дати "
            "приймаються у форматі YYYY-MM-DD, повному ISO 8601 або unix-секундах; "
            "дата 'YYYY-MM-DD' — доба за Києвом, для to_date включно до її кінця. "
            "to_date у майбутньому обрізається до зараз. Записи найновіші перші; "
            "якщо вікно влучило в ліміт записів (500 за замовчуванням, "
            "MONOBANK_PAGE_LIMIT), у відповіді "
            "possiblyTruncated=true і olderRangeEnd — час найстарішого запису: "
            "для продовження звернися до цього моменту або використай "
            "crawl_transactions, який дочитує сторінки автоматично. "
            "Суми: amountMinor у копійках рахунку, amount у одиницях валюти, "
            "amountUah — гривні: для гривневих операцій на валютному рахунку це "
            "фактичне списання з запису банку (rateSource='operation'), інакше — "
            "за збереженим курсом НБУ на дату, а де його немає — за останнім курсом monobank "
            "(None, якщо валюта "
            "рахунку чи курс невідомі: виклич get_client_info / "
            "get_currency_rates). "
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
        from_date: Annotated[str | int, Field(description=(
            "Початок періоду: YYYY-MM-DD, ISO 8601 або unix-секунди/мілісекунди"
        ))],
        to_date: Annotated[str | int, Field(description=(
            "Кінець періоду: YYYY-MM-DD (доба включно), ISO 8601 або "
            "unix-секунди/мілісекунди"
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
        if from_ts >= now_ts:
            raise ToolError(
                "from_date у майбутньому: monobank не віддає майбутні транзакції"
            )
        to_ts = min(to_ts, now_ts)  # напр. to_date=сьогодні — це кінець доби
        if to_ts - from_ts > STATEMENT_MAX_PERIOD_SECONDS:
            raise ToolError(
                "Період довший за 31 доба — monobank відповість 400. "
                "Розбий запит на вікна <=31 доби (краше — через "
                "crawl_transactions)."
            )
        store = CacheStore(config.cache_dir)
        # D-3: банк на неіснуючий accountId відповідає 400, а не 404 (гілка
        # NOT_FOUND у client.py для рахунків мертва). Ловимо чужий рахунок тут,
        # як це робить crawl_transactions («Рахунки не знайдені в client-info»).
        # Лише якщо client-info вже читали в цьому процесі: у кеші нового рахунку
        # може ще не бути. Інакше запит іде до банку, а 400 називає обидві
        # причини (період і рахунок).
        if ACCOUNT_ID_RE.match(account or ""):
            known = client.known_accounts
            if known and account not in known and account not in store.iter_accounts():
                raise ToolError(
                    "[NOT_FOUND] Рахунка немає серед ваших (id не знайдено в "
                    "client-info): " + account + ". Виклич get_client_info та "
                    "візьми звідти поле id."
                )
        try:
            items = await client.get_statement(account, from_ts, to_ts)
        except SafeError as exc:
            raise ToolError(str(exc)) from None

        rates = load_rates(store)
        account_currency = (
            client.known_accounts.get(account, {}).get("currencyCode")
            or store.account_currency(account)
        )
        rules = store.category_rules()
        rows = [
            project_transaction(
                item, account, account_currency, rates, categorize(item, rules)
            )
            for item in items
        ]
        truncated = len(items) >= config.page_limit
        oldest = min(
            (i["time"] for i in items if isinstance(i, dict) and isinstance(i.get("time"), int)),
            default=None,
        )
        return bank_json({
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
