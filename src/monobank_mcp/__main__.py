"""Точка входа: monobank-mcp (транспорт stdio; конфиг — змінні MONOBANK_*).

`monobank-mcp sync` — разове завантаження історії для cron: довгий crawl не
вкладається в таймаут MCP-інструмента.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import sys

SERVER_LOG_NAME = "server.log"
SERVER_LOG_MAX_BYTES = 5 * (1 << 20)
SERVER_LOG_BACKUPS = 3


def _setup_logging(cache_dir: str) -> None:
    """Настраивает логирование.

    MCP-клиенты показывают каждую строку stderr как [error], поэтому туда
    попадает только ERROR и выше. Операционный журнал пишется в server.log
    в кэш-каталоге (ротация по размеру). Токен API в журнал не попадает:
    клиент (client.py) никогда не логирует заголовки и тела ответов.
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setLevel(logging.ERROR)
    stderr_handler.setFormatter(
        logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    root.addHandler(stderr_handler)

    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    try:
        os.makedirs(cache_dir, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            os.path.join(cache_dir, SERVER_LOG_NAME),
            maxBytes=SERVER_LOG_MAX_BYTES,
            backupCount=SERVER_LOG_BACKUPS,
            encoding="utf-8",
        )
    except OSError:
        return  # не удалось создать лог-файл — остаёмся на ERROR-only stderr
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(file_handler)


async def _sync(config) -> int:
    """Курси й crawl усіх рахунків; JSON у stdout. Код виходу 1 — лише коли
    акаунт завершився з 'error' або стався фатальний SafeError/ToolError
    (недійсний токен, cache.lock зайнятий другим краулом); м'який збій курсів
    лишається warning'ом і полем nbuRates — код тоді 0."""
    from monobank_mcp.cache import CacheStore
    from monobank_mcp.client import MonobankClient, SafeError
    from monobank_mcp.tools.common import to_json
    from monobank_mcp.tools.crawler import ToolError, crawl_accounts
    from monobank_mcp.tools.currency import normalize_entry

    # shortcut: другий crawl відсікає crawl.lock, але решта запитів сервера ділить
    # квоту банку наосліп; міжпроцесний ліміт — якщо почнуться 429.
    client = MonobankClient(config)
    try:
        try:
            raw = await client.get_currency_rates()
            rates = [row for row in map(normalize_entry, raw) if row is not None]
            CacheStore(config.cache_dir).save_currency_rates(rates)
        except SafeError as exc:  # без свіжих курсів історія все одно потрібна
            logging.getLogger(__name__).warning("currency rates not refreshed: %s", exc.code)
        result = await crawl_accounts(client, config)
    except (SafeError, ToolError) as exc:
        print(f"Sync failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # без traceback: cron шле stderr поштою
        print(f"Sync failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        await client.aclose()
    print(to_json(result))
    failed = sum("error" in entry for entry in result["accounts"])
    if failed:
        print(f"Sync failed for {failed} account(s)", file=sys.stderr)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="monobank-mcp")
    parser.add_argument(
        "command", nargs="?", choices=["sync"],
        help="sync — завантажити історію в кеш і вийти; без аргументу — MCP-сервер (stdio)",
    )
    args = parser.parse_args(argv)
    # Кэш и выгрузки создаются только для владельца: 0600/0700.
    os.umask(0o077)
    from monobank_mcp.config import ConfigError, load_config

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    _setup_logging(config.cache_dir)

    if args.command == "sync":
        sys.exit(asyncio.run(_sync(config)))

    from monobank_mcp.server import create_server

    server = create_server(config)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
