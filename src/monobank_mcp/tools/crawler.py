"""Інструмент crawl_transactions: віконний завантажувач історії в локальний кеш."""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import MonobankClient, SafeError
from monobank_mcp.config import Config
from monobank_mcp.crawler import crawl_account
from monobank_mcp.tools.common import UAH, kyiv_day, parse_bound, split_csv, to_json
from monobank_mcp.tools.currency import CURRENCY_ALPHA, nbu_by_day

logger = logging.getLogger(__name__)


# Збій не конкретного рахунку, а зв'язку чи токена: решта рахунків теж впаде.
_SYSTEMIC_ERRORS = frozenset(
    {"RATE_LIMITED", "NETWORK_ERROR", "BANK_UNAVAILABLE", "TOKEN_REJECTED"}
)


async def refresh_nbu_rates(client: MonobankClient, store: CacheStore) -> str:
    """Дочитує курси НБУ від найстарішої операції до сьогодні; "ok" або текст помилки."""
    stats = store.stats().values()
    oldest = min((s["oldest"] for s in stats if s["oldest"] is not None), default=None)
    if oldest is None:
        return "ok"
    first, today = kyiv_day(oldest), kyiv_day(int(client.now()))
    # USD і EUR — завжди: у них analyze_spending рахує й гривневі рахунки.
    for code in sorted({840, 978} | {s["currencyCode"] for s in stats} - {UAH, None}):
        saved_first, saved_last = store.nbu_span(code)
        if code not in CURRENCY_ALPHA or (saved_first and saved_first <= first and saved_last >= today):
            continue
        start = saved_last if saved_first and saved_first <= first else first
        try:
            raw = await client.get_nbu_rates(CURRENCY_ALPHA[code], start, today)
        except SafeError as exc:
            return str(exc)
        store.save_nbu_rates(code, nbu_by_day(raw, code))
    return "ok"


def _lock_failure(exc: sqlite3.OperationalError) -> ToolError:
    """Не-BUSY збій блокування (пошкоджений файл, права, диск): ToolError
    людським текстом без службових деталей і шляхів ФС; оригінал — у лог (F11)."""
    logger.warning("crawl lock failed: %s", exc)
    return ToolError(
        "Не вдалося взяти блокування кешу для завантаження: перевір доступ до "
        "MONOBANK_CACHE_DIR (права доступу, вільне місце) і повтори "
        "crawl_transactions."
    )


@contextmanager
def _single_crawl(cache_dir: str) -> Iterator[None]:
    """Один crawl на кеш: ліміт банку спільний для сервера й `monobank-mcp sync`.

    Блокування SQLite працює на всіх ОС і зникає разом із процесом, що впав.
    """
    os.makedirs(cache_dir, exist_ok=True)
    try:
        lock = sqlite3.connect(
            os.path.join(cache_dir, "crawl.lock"), timeout=0, isolation_level=None
        )
    except sqlite3.OperationalError as exc:
        raise _lock_failure(exc) from None
    try:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise _lock_failure(exc) from None
            raise ToolError(
                "Завантаження вже триває (інший виклик або monobank-mcp sync). "
                "Не запускай ще одне: зачекай і перевір cache_status."
            ) from None
        yield
    finally:
        lock.close()


async def crawl_accounts(
    client: MonobankClient,
    config: Config,
    accounts: str = "all",
    since_ts: int | None = None,
    until_ts: int | None = None,
    full: bool = False,
) -> dict:
    """Тіло crawl_transactions — спільне для інструмента й `monobank-mcp sync`."""
    with _single_crawl(config.cache_dir):
        return await _crawl_accounts(client, config, accounts, since_ts, until_ts, full)


async def _crawl_accounts(
    client: MonobankClient,
    config: Config,
    accounts: str,
    since_ts: int | None,
    until_ts: int | None,
    full: bool,
) -> dict:
    now_ts = int(client.now())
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
    for index, account in enumerate(targets):
        # Реквізити — до crawl: обірваний crawl теж лишає записи в кеші.
        entry = client.known_accounts[account]
        store.set_account(
            account, currency=entry.get("currencyCode"), iban=entry.get("iban")
        )
        try:
            results.append(await crawl_account(
                client,
                store,
                account,
                now_ts=now_ts,
                since_ts=since_ts,
                until_ts=until_ts,
                full=full,
                empty_stop=config.empty_stop,
                page_limit=config.page_limit,
                full_empty_limit=config.full_empty_stop,
            ))
        except SafeError as exc:
            # Незавершений акаунт не повинен виглядати завершеним:
            # lastCrawl + stopReason='error:<code>' у сховищі, partial у
            # результаті (інакше cache_status показує лише count/newest/
            # oldest — як у live-лозі загиблі UAH-рахунки).
            store.mark_crawled(account, stop_reason=f"error:{exc.code}", synced_to=None)
            results.append({
                "account": account, "error": str(exc), "partial": True,
            })
            if exc.code in _SYSTEMIC_ERRORS:
                results.extend(
                    {"account": a, "error": "[SKIPPED] Не завантажувався через "
                                            "попередню помилку."}
                    for a in targets[index + 1:]
                )
                break
    return {
        "accounts": results,
        "nbuRates": await refresh_nbu_rates(client, store),
        "cacheDir": config.cache_dir,
        "pageLimit": config.page_limit,
        "note": (
            "stopReason: empty_stop — ліміт порожніх вікон (див. warning: "
            "старіша історія не перевірена), "
            "reached_since — досягнуто 'since', "
            "incremental — дочитано нове поверх повної історії, "
            "reached_history_start — досягнуто 2017 року, "
            "reached_data_floor — старіші вікна відхилені банком (400): "
            "глибше даних немає; відбиті діапазони — у rejectedRanges. "
            "partial/error — рахунок завантажено не повністю (у кеші — "
            "лише вже отримані вікна, stopReason='error:<code>'); "
            "виклич crawl повторно для таких рахунків."
        ),
    }


def register(mcp: MCPServer, client: MonobankClient, config: Config) -> None:
    @mcp.tool(
        name="crawl_transactions",
        title="Завантажити історію транзакцій у кеш",
        description=(
            "Завантажити історію транзакцій monobank у локальний кеш вікнами по "
            "31 доба (ліміт API), автоматично дочитуючи повні сторінки (500 "
            "записів). Записи оновлюються за id (холд замінюється проведеною "
            "операцією), checkpoint зберігається на диск після кожного вікна. "
            "Повторний виклик після обриву чи таймауту продовжує з місця "
            "зупинки й добирає пропуски; що лишилося — cache_status.gaps. "
            "Зупинка: MONOBANK_EMPTY_STOP (по замовчуванню 12) послідовних "
            "порожніх вікон на акаунт або досягнення 'since'. Перший виклик "
            "без since читає всю історію, наступні — лише нове й пропуски (з перекриттям "
            "30 діб для холдів), тож виклик для оновлення дешевий. accounts='all' — усі рахунки (з ФОП) та "
            "jars з get_client_info; або id через кому. full=true — перечитати "
            "всю історію заново, ігноруючи порожні вікна. Для тривалого "
            "добору історії виставіть MONOBANK_REQUEST_INTERVAL=3.0: банк "
            "робить 429 липкими після довгого краулу, а повільніший темп "
            "заздалегідь дешевший за backoff. Повертає на акаунт "
            "{account, count, oldest, stopReason} (за потреби — "
            "warning, possiblyTruncated і rejectedRanges: діапазони, відбиті банком "
            "через 400) або {account, error, partial}. Після crawl читайте кеш "
            "через read_cache / analyze_spending — без мережі."
        ),
        annotations=ToolAnnotations(
            read_only_hint=False,  # пише історію на диск у кеш (зразок export_cache)
            destructive_hint=False,
            idempotent_hint=True,  # upsert за id: повторний виклик безпечний
            open_world_hint=True,
        ),
    )
    async def crawl_transactions(
        accounts: Annotated[str, Field(description=(
            "'all' (по замовчуванню) або ідентифікатори рахунків через кому "
            "з get_client_info"
        ))] = "all",
        since: Annotated[str | int | None, Field(description=(
            "Найдавніша дата історії: YYYY-MM-DD, ISO 8601 або unix-секунди/"
            "мілісекунди. Без значення — вся історія вперше, далі лише нове"
        ))] = None,
        until: Annotated[str | int | None, Field(description=(
            "Верхня межа періоду (по замовчуванню — зараз)"
        ))] = None,
        full: Annotated[bool, Field(description=(
            "True — перечитати всю історію з самого початку, не зупиняючись "
            "на порожніх вікнах (MONOBANK_EMPTY_STOP); для такого краулу без "
            "since діє стеля MONOBANK_FULL_EMPTY_STOP (типово 24) поспіль "
            "порожніх вікон"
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
        if since_ts is not None and until_ts is not None and since_ts > until_ts:
            raise ToolError(
                "'since' пізніший за 'until': період порожній. Показник since "
                "має бути датою, старішою за until (або прибери один із них)."
            )

        return to_json(await crawl_accounts(
            client, config, accounts, since_ts, until_ts, full
        ))
