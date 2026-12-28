"""Інструмент export_cache: викид кешу у CSV/JSON внутрішньо каталогу вигрузок."""

from __future__ import annotations

import csv
import io
import os
import re
import time
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient
from monobank_mcp.config import Config
from monobank_mcp.ledger import load_entries
from monobank_mcp.tools.cache import _select_accounts
from monobank_mcp.tools.common import project_transaction, rate_lookup, to_json

CSV_COLUMNS = [
    "id", "account", "time", "timeIso", "description", "mcc", "category",
    "hold", "currencyCode", "operationCurrencyCode", "amountMinor", "amount",
    "amountUah", "amountUnit", "ownTransfer", "transferMatch",
]
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_EXT_BY_FORMAT = {"csv": ".csv", "json": ".json"}

# Додатково до «одне ім'я файла без сегментів» блокуємо символи, які можуть
# змінити сенс шляху на інших ОС або в shell: роздільники (/ \), Windows-
# роздільник диска (:), спецсимволи та control-символи (включно з NUL/newline).
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="export_cache",
        title="Експорт кешу в CSV або JSON",
        description=(
            "Записати транзакції з локального кешу у файл CSV або JSON у "
            "каталозі MONOBANK_EXPORT_DIR (по замовчуванню <MONOBANK_CACHE_DIR>"
            "/exports) і повернути шлях та кількість рядків. Параметр path — "
            "лише ім'я файла без каталогів (..,.absolute paths та вихід за "
            "межі каталогу відхиляються); розширення має відповідати format. "
            "Без path — ім'я генерується автоматично (transactions-<timestamp>."
            "csv|json). Наявний файл не перезаписується. Експорт не робить запитів до банку: тільки локальний "
            "кеш після crawl_transactions."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,  # створює файл на диску
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def export_cache(
        format: Annotated[Literal["csv", "json"], Field(description=(
            "Формат файла: 'csv' (по замовчуванню) або 'json'"
        ))] = "csv",
        path: Annotated[str | None, Field(description=(
            "Бажане ім'я файла (без каталогів), наприклад 'vitraty.csv'. "
            "Порожнє — згенерувати автоматично"
        ))] = None,
        accounts: Annotated[str, Field(description=(
            "'all' (по замовчуванню) або id рахунків через кому"
        ))] = "all",
    ) -> str:
        if format not in _EXT_BY_FORMAT:
            raise ToolError("format має бути 'csv' або 'json'")
        export_dir = os.path.realpath(config.export_dir)

        # Allowlist: одне ім'я файла без шляхових сегментів.
        if path:
            if path != os.path.basename(path) or path in (".", "..") or ".." in path:
                raise ToolError(
                    "path має бути простим іменем файла без каталогів "
                    "(наприклад 'vitraty.csv'); вихід за межі каталогу "
                    "вигрузок заборонено"
                )
            if _UNSAFE_NAME_RE.search(path):
                raise ToolError(
                    "path містить заборонені символи (роздільники шляху, ':', "
                    "'*', '?', кутові дужки, vertical bar, control-символи)"
                )
            if not path.lower().endswith(_EXT_BY_FORMAT[format]):
                raise ToolError(
                    f"розширення файла має відповідати формату '{format}' "
                    f"({_EXT_BY_FORMAT[format]})"
                )
            name = path
        else:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
            name = f"transactions-{stamp}{_EXT_BY_FORMAT[format]}"

        target = os.path.realpath(os.path.join(export_dir, name))
        if target != export_dir and not target.startswith(export_dir + os.sep):
            raise ToolError("шлях поза каталогом вигрузок — відхилено")

        store = CacheStore(config.cache_dir)
        lookup = rate_lookup(store.load_currency_rates())
        rows: list[dict] = []
        for entry in load_entries(store, _select_accounts(store, accounts)):
            row = project_transaction(
                entry.record, entry.account, entry.currency, lookup, entry.category
            )
            row["ownTransfer"] = entry.own_transfer
            row["transferMatch"] = entry.transfer
            rows.append(row)
        rows.sort(key=lambda r: (r.get("account") or "", r.get("time") or 0))

        os.makedirs(export_dir, exist_ok=True)
        if format == "csv":
            buffer = io.StringIO()
            writer = csv.DictWriter(buffer, fieldnames=CSV_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                # Опис задає третя сторона: не даємо Excel виконати його як формулу.
                if str(row["description"] or "").startswith(_FORMULA_PREFIXES):
                    row["description"] = "'" + row["description"]
                writer.writerow(row)
            payload = buffer.getvalue()
        else:
            payload = to_json(rows)
        # CSV — з BOM (Excel), JSON — чистий UTF-8.
        encoding = "utf-8-sig" if format == "csv" else "utf-8"
        try:
            with open(target, "x", encoding=encoding, newline="") as f:
                f.write(payload)
        except FileExistsError:
            raise ToolError(
                f"файл {name} уже існує — обери інше ім'я (перезапису немає)"
            ) from None

        return to_json({
            "path": target,
            "format": format,
            "rows": len(rows),
            "note": "Файл записано в межах MONOBANK_EXPORT_DIR.",
        })
