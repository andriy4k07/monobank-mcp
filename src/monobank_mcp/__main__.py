"""Точка входа: monobank-mcp (транспорт stdio; конфиг — змінні MONOBANK_*)."""

from __future__ import annotations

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


def main() -> None:
    # Кэш и выгрузки создаются только для владельца: 0600/0700.
    os.umask(0o077)
    from monobank_mcp.config import ConfigError, load_config

    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)

    _setup_logging(config.cache_dir)

    from monobank_mcp.server import create_server

    server = create_server(config)
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
