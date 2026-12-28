"""Віконний crawler історії транзакцій monobank.

API дозволяє один виклик /personal/statement максимум на 31 добу і максимум
500 записів на виклик. Тому історія читається вікнами:

- вікна по 31 добу назад від now (або `until`) до `since` чи HISTORY_FLOOR_TS;
- повна сторінка (len >= page_limit) дочитується за правилом специфікації:
  повторити запит, змінивши `to` на час найстарішої отриманої транзакції;
- сусідні вікна й сторінки мають спільну межу, дублі прибирає upsert за id;
- зупинка після `empty_stop` послідовних порожніх вікон на акаунт (для full
  без since — стеля `full_empty_limit`, бо 100+ порожніх вікон до floor
  лише марнують 429-квоту);
- якщо вся історія вже завантажена (synced_to), без `since` читається лише
  нове з перекриттям INCREMENTAL_OVERLAP_SECONDS;
- checkpoint на диск після кожного вікна — переживає обрив посеред акаунта.

Тестується з підставним клієнтом: без мережі й без снів.

HTTP 400 на вікні (банк відхиляє давні періоди) не вбиває історію рахунку:
вікно звужується бінарно (спочатку навпіл, рекурсивно, поки не залишаться
під-вікна по REJECT_SPLIT_MIN_SECONDS); під-вікна, що стабільно 400-лять,
пропускаються з записом у rejectedRanges. Два поспіль повністю відбиті вікна
означають, що старіших даних банк не віддає, — stopReason reached_data_floor.
"""

from __future__ import annotations

import logging

from monobank_mcp.client import SafeError, mask_account
from monobank_mcp.config import HISTORY_FLOOR_TS, STATEMENT_MAX_PERIOD_SECONDS

logger = logging.getLogger(__name__)

# Перекриття ловить холди, проведені чи скасовані після минулого crawl. 30 діб
# разом із новою добою вміщаються в одне вікно, тож щоденне оновлення — 1 запит.
INCREMENTAL_OVERLAP_SECONDS = 30 * 86400

# Бінарне звуження вікна при HTTP 400: найменше під-вікно, 2 доби (з діапазону
# 1–3 доби) — далі дробити безсенсовно, таке вікно вважається відбитим.
REJECT_SPLIT_MIN_SECONDS = 2 * 86400
# Стільки поспіль вікон, відбитих повністю (≥ половини періоду), сприймаються
# як «старіших даних немає»: подальше крутіння до floor лише жере 429.
CONSECUTIVE_REJECTED_FLOOR = 2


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


async def _fetch_window_resilient(
    client, account: str, frm: int, to: int, page_limit: int
) -> tuple[list[dict], bool, list[tuple[int, int]]]:
    """_fetch_window, що виживає під HTTP 400 (банк відхиляє давні вікна).

    При BANK_REJECTED_REQUEST вікно ділиться навпіл і обидві половини
    тягнуться рекурсивно, аж до під-вікон у REJECT_SPLIT_MIN_SECONDS.
    Таке найменше під-вікно, що теж 400-ить, пропускається й повертається
    у третьому елементі (список відбитих (frm, to)). Інші коди SafeError
    (429, мережа…) летять догори — їх звуження не лікує.
    """
    try:
        items, window_truncated = await _fetch_window(client, account, frm, to, page_limit)
        return items, window_truncated, []
    except SafeError as exc:
        if exc.code != "BANK_REJECTED_REQUEST":
            raise
    if to - frm <= REJECT_SPLIT_MIN_SECONDS:
        logger.warning(
            "statement window rejected (HTTP 400): account=%s "
            "dateFrom=%s dateTo=%s — skipped",
            mask_account(account), frm, to,
        )
        return [], False, [(frm, to)]
    mid = frm + (to - frm) // 2
    newer, newer_trunc, newer_rejected = await _fetch_window_resilient(
        client, account, mid, to, page_limit
    )
    older, older_trunc, older_rejected = await _fetch_window_resilient(
        client, account, frm, mid, page_limit
    )
    return (
        newer + older,
        newer_trunc or older_trunc,
        newer_rejected + older_rejected,
    )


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
    full_empty_limit: int = 24,
) -> dict:
    """Крутить один акаунт; повертає {account, count, oldest, stopReason}.

    full_empty_limit — стеля поспіль порожніх вікон для full-краулу без
    since: MONOBANK_EMPTY_STOP на full не діє (щоб не губити рідкісні
    транзакції), але й крутити 100+ порожніх вікон до самого floor —
    марне жерло 429-квоти.
    """
    to = min(until_ts if until_ts is not None else now_ts, now_ts)
    until = to
    synced_to = store.synced_to(account)
    incremental = since_ts is None and not full and synced_to is not None
    if incremental:
        lower, stop_reason = synced_to - INCREMENTAL_OVERLAP_SECONDS, "incremental"
    elif since_ts is not None:
        lower, stop_reason = since_ts, "reached_since"
    else:
        lower, stop_reason = HISTORY_FLOOR_TS, "reached_history_start"
    lower = max(lower, HISTORY_FLOOR_TS)

    total_added = 0
    oldest: int | None = None
    empty_run = 0
    truncated = False
    rejected_ranges: list[tuple[int, int]] = []
    fully_rejected_run = 0

    while to > lower:
        frm = max(to - STATEMENT_MAX_PERIOD_SECONDS, lower)
        items, window_truncated, rejected = await _fetch_window_resilient(
            client, account, frm, to, page_limit
        )
        truncated = truncated or window_truncated or bool(rejected)
        # Stale-hold purge лише для вікна, прочитаного повністю.
        total_added += store.add_records(  # checkpoint після вікна
            account, items,
            window=None if (window_truncated or rejected) else (frm, to),
        )
        times = _times(items)
        if times:
            oldest = min(times) if oldest is None else min(oldest, *times)
            empty_run = 0
        else:
            empty_run += 1
        rejected_ranges.extend(rejected)
        # «Повністю відбите» — відмова покриває хоча б половину вікна й
        # жодного запису не прийшло: сигнал, що старіші дані недоступні.
        rejected_span = sum(t - f for f, t in rejected)
        fully_rejected_run = (
            fully_rejected_run + 1
            if not times and rejected_span * 2 >= to - frm
            else 0
        )

        to = frm
        if fully_rejected_run >= CONSECUTIVE_REJECTED_FLOOR:
            stop_reason = "reached_data_floor"
            break
        if not full and not incremental and empty_run >= empty_stop:
            stop_reason = "empty_stop"
            break
        if full and since_ts is None and empty_run >= full_empty_limit:
            stop_reason = "empty_stop"
            break

    if rejected_ranges and stop_reason == "reached_history_start":
        # До floor дійшли, але старіше — відбите банком, а не порожнє.
        stop_reason = "reached_data_floor"

    # Історія суцільна до `until`, якщо читали без since або дійшли (to) до вже
    # завантаженого. Інакше між ними діра, і synced_to не рухаємо.
    contiguous = since_ts is None or (synced_to is not None and to <= synced_to)
    store.mark_crawled(
        account,
        stop_reason=stop_reason,
        synced_to=max(until, synced_to or 0) if contiguous else None,
    )
    result = {
        "account": account,
        "count": total_added,
        "oldest": oldest,
        "stopReason": stop_reason,
    }
    if truncated:
        result["possiblyTruncated"] = True
    if rejected_ranges:
        result["rejectedRanges"] = [
            {"dateFrom": f, "dateTo": t} for f, t in rejected_ranges
        ]
    return result
