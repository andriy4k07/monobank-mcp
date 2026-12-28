"""Інструмент crawl_transactions: віконний завантажувач історії в локальний кеш."""

from __future__ import annotations

import logging
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient, SafeError
from monobank_mcp.config import Config
from monobank_mcp.crawler import crawl_account
from monobank_mcp.tools.common import parse_bound, split_csv, to_json

logger = logging.getLogger(__name__)


def _account_currency(data: dict, account: str) -> int | None:
    for group in ("accounts", "jars"):
        for entry in data.get(group) or []:
            if isinstance(entry, dict) and entry.get("id") == account:
                code = entry.get("currencyCode")
                return code if isinstance(code, int) else None
    return None


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="crawl_transactions",
        title="Завантажити історію транзакцій у кеш",
        description=(
            "Завантажити історію транзакцій monobank у локальний кеш вікнами по "
            "31 доба (ліміт API), автоматично нарізаючи 7-денні підвікна, коли вікно "
            "влучило в ліміт записів (500 за замовчуванням, MONOBANK_PAGE_LIMIT). "
            "Записи дедуплікуються за id, "
            "checkpoint зберігається на диск після кожного акаунта. Зупинка: "
            "MONOBANK_EMPTY_STOP (по замовчуванню 12) послідовних порожніх вікон "
            "на акаунт, досягнення 'since', або найстарішої транзакції з "
            "/personal/transactions/cursor. accounts='all' — усі рахунки та "
            "jars з get_client_info; або id через кому. full=true — крутити до "
            "початку історії, ігноруючи порожні вікна. Повертає на акаунт "
            "{account, count, oldest, stopReason}. Після crawl читайте кеш "
            "через read_cache / analyze_spending — без мережі."
        ),
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=True,
        ),
    )
    async def crawl_transactions(
        accounts: Annotated[str, Field(description=(
            "'all' (по замовчуванню) або ідентифікатори рахунків через кому "
            "з get_client_info"
        ))] = "all",
        since: Annotated[str | None, Field(description=(
            "Найдавніша дата історії: YYYY-MM-DD, ISO 8601 або unix-секунди. "
            "Без значення — крутити до початку історії/порожніх вікон"
        ))] = None,
        until: Annotated[str | None, Field(description=(
            "Верхня межа періоду (по замовчуванню — зараз)"
        ))] = None,
        full: Annotated[bool, Field(description=(
            "True — не зупинятися на порожніх вікнах (MONOBANK_EMPTY_STOP), "
            "читати до самого початку історії"
        ))] = False,
    ) -> str:
        now_ts = int(client.now())
        try:
            since_ts = parse_bound(since, "since", now_ts) if since else None
            until_ts = parse_bound(until, "until", now_ts) if until else None
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if until_ts is not None and until_ts > now_ts:
            until_ts = now_ts  # 'until' у майбутньому обрезаємо до зараз

        try:
            info = await client.get_client_info()
        except SafeError as exc:
            raise ToolError(str(exc)) from None

        all_ids = [
            entry["id"]
            for group in ("accounts", "jars")
            for entry in info.get(group) or []
            if isinstance(entry, dict)
            and entry.get("id")
            and entry.get("type") != "fop"
        ]
        if accounts.strip().lower() in ("", "all"):
            targets = all_ids
        else:
            requested = split_csv(accounts)
            unknown = [a for a in requested if a not in all_ids]
            if unknown:
                raise ToolError(
                    "Рахунки не знайдені в client-info: "
                    + ", ".join(unknown)
                    + ". Виклич get_client_info та візьми звідти поле id."
                )
            targets = requested
        if not targets:
            raise ToolError("Немає рахунків для завантаження")

        store = CacheStore(config.cache_dir)
        results = []
        for account in targets:
            # Валюта акаунта — для коректної конвертації в read_cache.
            currency = _account_currency(info, account)
            result = await crawl_account(
                client,
                store,
                account,
                now_ts=now_ts,
                since_ts=since_ts,
                until_ts=until_ts,
                full=full,
                empty_stop=config.empty_stop,
                page_limit=config.page_limit,
            )
            if currency is not None:
                store.set_account_currency(account, currency)
            results.append(result)
        return to_json({
            "accounts": results,
            "cacheDir": config.cache_dir,
            "pageLimit": config.page_limit,
            "note": (
                "stopReason: empty_stop — Reached the empty window limit, "
                "reached_since — limit reached 'since', "
                "reached_history_start — oldest transaction from cursor."
            ),
        })
