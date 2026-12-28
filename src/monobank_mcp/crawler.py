"""Віконний crawler історії транзакцій monobank.

API дозволяє один виклик /personal/statement максимум на 31 добу і максимум
500 записів на виклик. Тому історія читається вікнами:

- вікна по 31 добу назад від now (або `until`) до `since` чи HISTORY_FLOOR_TS;
- повна сторінка (len >= page_limit) дочитується за правилом специфікації:
  повторити запит, змінивши `to` на час найстарішої отриманої транзакції;
- сусідні вікна й сторінки мають спільну межу, дублі прибирає upsert за id;
- зупинка після `empty_stop` послідовних порожніх вікон на акаунт;
- checkpoint на диск після кожного вікна — переживає обрив посеред акаунта.

Тестується з підставним клієнтом: без мережі й без снів.
"""

from __future__ import annotations

from monobank_mcp.config import HISTORY_FLOOR_TS, STATEMENT_MAX_PERIOD_SECONDS


def _times(items: list[dict]) -> list[int]:
    return [i["time"] for i in items if isinstance(i, dict) and isinstance(i.get("time"), int)]


async def _fetch_window(
    client, account: str, frm: int, to: int, page_limit: int
) -> tuple[list[dict], bool]:
    """Усі сторінки вікна [frm, to]; другий елемент — чи могли записи загубитися."""
    page = await client.get_statement(account, frm, to)
    items = list(page)
    truncated = False
    while len(page) >= page_limit:
        oldest = min(_times(page), default=None)
        if oldest is None or oldest > to:
            return items, True  # відповідь не за контрактом: гортати нема за чим
        if oldest == to:
            # Уся сторінка в одній секунді: решту цієї секунди API не віддасть.
            truncated = True
            oldest -= 1
        if oldest <= frm:
            break
        to = oldest
        page = await client.get_statement(account, frm, to)
        items.extend(page)
    return items, truncated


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
) -> dict:
    """Крутить один акаунт; повертає {account, count, oldest, stopReason}."""
    to = min(until_ts if until_ts is not None else now_ts, now_ts)
    lower = max(since_ts if since_ts is not None else HISTORY_FLOOR_TS, HISTORY_FLOOR_TS)
    stop_reason = "reached_since" if since_ts is not None else "reached_history_start"

    total_added = 0
    oldest: int | None = None
    empty_run = 0
    truncated = False

    while to > lower:
        frm = max(to - STATEMENT_MAX_PERIOD_SECONDS, lower)
        items, window_truncated = await _fetch_window(client, account, frm, to, page_limit)
        truncated = truncated or window_truncated
        total_added += store.add_records(  # checkpoint після вікна
            account, items, window=None if window_truncated else (frm, to)
        )
        times = _times(items)
        if times:
            oldest = min(times) if oldest is None else min(oldest, *times)
            empty_run = 0
        else:
            empty_run += 1

        if not full and empty_run >= empty_stop:
            stop_reason = "empty_stop"
            break
        to = frm

    records = store.load_account(account)
    all_times = _times(records)
    cached_oldest = min(all_times, default=None)
    store.mark_crawled(
        account,
        count=len(records),
        oldest=cached_oldest,
        newest=max(all_times, default=None),
        stop_reason=stop_reason,
    )
    result = {
        "account": account,
        "count": total_added,
        "oldest": oldest if oldest is not None else cached_oldest,
        "stopReason": stop_reason,
    }
    if truncated:
        result["possiblyTruncated"] = True
    return result
