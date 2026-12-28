"""Віконний crawler історії транзакцій monobank.

API дозволяє один виклик /personal/statement максимум на 31 добу і максимум
500 записів на виклик (офіційна OpenAPI-специфікація: «не більше 500»;
MONOBANK_PAGE_LIMIT за замовчуванням 500). Тому історія читається вікнами:

- вікна по 31 добу назад від now (або `until`);
- вікно, що влучило в ліміт записів (len >= page_limit), нарізається
  підвікнами по 7 діб; підвікно теж на межі — вікно позначається truncated;
- дедуплікація за id (вікна перекриваються на 1 с, щоб не втратити записи
  на межі);
- зупинка після `empty_stop` послідовних порожніх вікон на акаунт (або на
  `since`, або на початку історії з /personal/transactions/cursor);
- checkpoint на диск після кожного акаунта (і після кожного непорожнього
  вікна — переживає обрив посеред акаунта).

Чисті функції (split_windows/subslice/crawl-цикл із підставним клієнтом)
тестуються без мережі й без снів.
"""

from __future__ import annotations

import logging

from monobank_mcp.config import (
    CRAWLER_SUBSLICE_DAYS,
    DAY_SECONDS,
    STATEMENT_MAX_PERIOD_SECONDS,
)

logger = logging.getLogger(__name__)


def split_windows(start_ts: int, end_ts: int, max_seconds: int) -> list[tuple[int, int]]:
    """Розрізає (start_ts, end_ts] на спадні вікна довжиною <= max_seconds.

    Межі вікон перекриваються на 1 с (кінець попереднього = початок
    наступного): запис рівно на межі не губиться, дедуплікація за id
    прибирає повтор.
    """
    windows: list[tuple[int, int]] = []
    if end_ts <= start_ts or max_seconds <= 0:
        return windows
    to = end_ts
    while to > start_ts:
        frm = max(start_ts, to - max_seconds)
        windows.append((frm, to))
        if frm == start_ts:
            break
        to = frm
    return windows


def subslice_windows(from_ts: int, to_ts: int, days: int = CRAWLER_SUBSLICE_DAYS) -> list[tuple[int, int]]:
    """Підвікна по `days` діб для вікна, що влучило в ліміт записів."""
    return split_windows(from_ts, to_ts, days * DAY_SECONDS)


def merge_new(existing_ids: set[str], items: list[dict]) -> tuple[list[dict], set[str]]:
    """(список нових записів, оновлений set id) — дедуплікація за id."""
    fresh: list[dict] = []
    ids = set(existing_ids)
    for item in items:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        key = str(item["id"])
        if key in ids:
            continue
        ids.add(key)
        fresh.append(item)
    return fresh, ids


def _times(items: list[dict]) -> list[int]:
    return [i["time"] for i in items if isinstance(i, dict) and isinstance(i.get("time"), int)]


async def _history_start(client, account: str) -> int | None:
    """Найстаріша відома транзакція акаунта з /personal/transactions/cursor.

    Ендпоінт нестабільний/недоступний — повертає None, crawler просто
    не отримає цієї підказки (zупиниться за empty_stop).
    """
    try:
        entries = await client.get_transactions_cursor()
    except Exception as exc:  # noqa: BLE001 — підказка, не критичний шлях
        logger.info("cursor unavailable for %s: %s", account, type(exc).__name__)
        return None
    for entry in entries:
        if isinstance(entry, dict) and entry.get("account") == account:
            oldest = entry.get("oldest")
            if isinstance(oldest, dict) and isinstance(oldest.get("time"), int):
                return int(oldest["time"])
    return None


async def crawl_account(
    client,
    store,
    account: str,
    *,
    now_ts: int,
    since_ts: int | None = None,
    until_ts: int | None = None,
    full: bool = False,
    empty_stop: int,
    page_limit: int,
    subslice_days: int = CRAWLER_SUBSLICE_DAYS,
) -> dict:
    """Крутить один акаунт; повертає {account, count, oldest, stopReason}."""
    until = min(until_ts if until_ts is not None else now_ts, now_ts)
    history_start = await _history_start(client, account)

    # Нижня межа, до якої крутимо: since, інакше — початок історії з cursor.
    lower: int | None = since_ts
    default_reason = "empty_stop"
    if lower is None and history_start is not None:
        lower = history_start
        default_reason = "reached_history_start"

    seen_ids = store.known_ids(account)
    total_added = 0
    oldest: int | None = None
    empty_run = 0
    truncated = False
    stop_reason = default_reason
    to = until

    while to > (lower if lower is not None else 0):
        frm = to - STATEMENT_MAX_PERIOD_SECONDS
        if lower is not None:
            frm = max(frm, lower)
        items = await client.get_statement(account, frm, to)
        if len(items) >= page_limit:
            # Вікно влучило в ліміт записів (>= MONOBANK_PAGE_LIMIT, за
            # специфікою це 500; безпечна межа — якщо real-cap вищий,
            # надмірне дрібнення не губить дані): дрібимо 7-денними підвікнами.
            window_items: list[dict] = []
            window_truncated = False
            for s_frm, s_to in subslice_windows(frm, to, subslice_days):
                sub_items = await client.get_statement(account, s_frm, s_to)
                window_items.extend(sub_items)
                if len(sub_items) >= page_limit:
                    window_truncated = True
                    break
            items = window_items
            if window_truncated:
                truncated = True
        fresh, seen_ids = merge_new(seen_ids, items)
        if fresh:
            store.add_records(account, fresh)  # checkpoint після вікна
            total_added += len(fresh)
        times = _times(items)
        if times:
            window_oldest = min(times)
            oldest = window_oldest if oldest is None else min(oldest, window_oldest)
            empty_run = 0
        else:
            empty_run += 1

        if not full and empty_run >= empty_stop:
            stop_reason = "empty_stop"
            break
        if lower is not None and frm <= lower:
            stop_reason = (
                "reached_since" if since_ts is not None else "reached_history_start"
            )
            break
        to = frm

    records = store.load_account(account)
    meta = store.stats()["accounts"].get(account, {})
    all_times = _times(records)
    store.mark_crawled(
        account,
        count=len(records),
        oldest=min(all_times) if all_times else None,
        newest=max(all_times) if all_times else None,
        stop_reason=stop_reason,
    )
    result = {
        "account": account,
        "count": total_added,
        "oldest": oldest if oldest is not None else meta.get("oldest"),
        "stopReason": stop_reason,
    }
    if truncated:
        result["possiblyTruncated"] = True
    return result
