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
- інтервали, підтверджені банком і старші за INCREMENTAL_OVERLAP_SECONDS,
  запам'ятовуються (coverage) і вдруге не читаються, крім full: повторний
  виклик продовжує обірваний crawl і добирає діри; від найстарішого
  непроведеного холду (до HOLD_RECHECK_SECONDS) історія перечитується;
- якщо вся історія вже проходилась (synced_to), без `since` читається лише
  нове (ще не в coverage) та відомі діри;
- checkpoint на диск після кожного вікна — переживає обрив посеред акаунта.

Тестується з підставним клієнтом: без мережі й без снів.

HTTP 400 на вікні (банк відхиляє давні періоди) не вбиває історію рахунку:
вікно звужується бінарно (спочатку навпіл, рекурсивно, поки не залишаться
під-вікна по REJECT_SPLIT_MIN_SECONDS); під-вікна, що стабільно 400-лять,
пропускаються з записом у rejectedRanges. Два поспіль повністю відбиті вікна
означають, що старіших даних банк не віддає, — stopReason reached_data_floor
(не в докачуванні). Відомі діри докачування пробує одним запитом на вікно.
"""

from __future__ import annotations

import logging

from monobank_mcp.client import SafeError, mask_account
from monobank_mcp.config import HISTORY_FLOOR_TS, STATEMENT_MAX_PERIOD_SECONDS
from monobank_mcp.tools.common import kyiv_day

logger = logging.getLogger(__name__)

# Перекриття ловить холди, проведені чи скасовані після минулого crawl. 30 діб
# разом із новою добою вміщаються в одне вікно, тож щоденне оновлення — 1 запит.
INCREMENTAL_OVERLAP_SECONDS = 30 * 86400
# Готель чи застава проводяться й пізніше: поки в кеші є холд, історія від нього
# перечитується попри coverage. Старший холд вважаємо вічним: зайві запити марні.
HOLD_RECHECK_SECONDS = 90 * 86400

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
            # Повна сторінка закінчилася на нижній межі вікна: решту записів
            # того ж часу гортання не дочитає — без позначки coverage мовчки
            # закривав би діру з втраченим хвостом (F1).
            return items, True
        to = oldest
        page = await client.get_statement(account, frm, to)
        items.extend(page)
    return items, truncated


def _subtract(
    span: tuple[int, int], covered: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Частини span поза covered (інтервали без перетинів), новіші перші."""
    frm, to = span
    rest = []
    for start, end in sorted(covered, reverse=True):
        if end <= frm or start >= to:
            continue
        if end < to:
            rest.append((end, to))
        to = start
    if to > frm:
        rest.append((frm, to))
    return rest


async def _rejects(client, account: str, frm: int, to: int) -> bool:
    """Чи банк відповідає HTTP 400 на цей період."""
    try:
        await client.get_statement(account, frm, to)
    except SafeError as exc:
        if exc.code != "BANK_REJECTED_REQUEST":
            raise
        return True
    return False


async def _fetch_above_floor(
    client, account: str, frm: int, to: int, page_limit: int
) -> tuple[list[dict], bool, list[tuple[int, int]]]:
    """Вікно, відбите разом зі своїм найстарішим краєм: банк не віддає нічого до
    першої операції рахунку. Шукаємо цю межу двійковим пошуком — кілька запитів
    замість десятків, які коштує дроблення обох половин."""
    bad, good = frm, to - REJECT_SPLIT_MIN_SECONDS
    if await _rejects(client, account, good, to):
        return [], False, [(frm, to)]
    while good - bad > REJECT_SPLIT_MIN_SECONDS:
        mid = bad + (good - bad) // 2
        if await _rejects(client, account, mid, to):
            bad = mid
        else:
            good = mid
    items, truncated = await _fetch_window(client, account, good, to, page_limit)
    return items, truncated, [(frm, good)]


async def _fetch_window_resilient(
    client, account: str, frm: int, to: int, page_limit: int,
    split_min: int = REJECT_SPLIT_MIN_SECONDS,
) -> tuple[list[dict], bool, list[tuple[int, int]]]:
    """_fetch_window, що виживає під HTTP 400 (банк відхиляє давні вікна).

    При BANK_REJECTED_REQUEST вікно ділиться навпіл і обидві половини
    тягнуться рекурсивно, аж до під-вікон у split_min секунд.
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
    if to - frm <= split_min:
        logger.warning(
            "statement window rejected (HTTP 400): account=%s "
            "dateFrom=%s dateTo=%s — skipped",
            mask_account(account), frm, to,
        )
        return [], False, [(frm, to)]
    if to - frm > STATEMENT_MAX_PERIOD_SECONDS // 2 and await _rejects(
        client, account, frm, frm + REJECT_SPLIT_MIN_SECONDS
    ):
        return await _fetch_above_floor(client, account, frm, to, page_limit)
    mid = frm + (to - frm) // 2
    newer, newer_trunc, newer_rejected = await _fetch_window_resilient(
        client, account, mid, to, page_limit, split_min
    )
    older, older_trunc, older_rejected = await _fetch_window_resilient(
        client, account, frm, mid, page_limit, split_min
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
    until = min(until_ts if until_ts is not None else now_ts, now_ts)
    synced_to = store.synced_to(account)
    covered = store.coverage(account)
    incremental = since_ts is None and not full and synced_to is not None
    if incremental:
        lower, stop_reason = synced_to - INCREMENTAL_OVERLAP_SECONDS, "incremental"
        if covered:
            lower = min(lower, covered[0][0])  # щоб дістати й старі діри
    elif since_ts is not None:
        lower, stop_reason = since_ts, "reached_since"
    else:
        lower, stop_reason = HISTORY_FLOOR_TS, "reached_history_start"
    lower = max(lower, HISTORY_FLOOR_TS)
    hold = store.oldest_hold(account, now_ts - HOLD_RECHECK_SECONDS)
    if hold is not None:
        covered = [(start, min(end, hold - 1)) for start, end in covered if start < hold - 1]
    spans = [(lower, until)] if full else _subtract((lower, until), covered)

    total_added = 0
    oldest: int | None = None
    truncated = False
    # synced_to рухає лише підтвердження самого `until`: відбитий 400-хвіст (F2)
    # не можна видавати за повну синхронізацію, навіть якщо старіша частина
    # вікна прочитана. Порожня відповідь банку — теж підтвердження.
    until_confirmed = any(start <= until <= end for start, end in covered)
    rejected_ranges: list[tuple[int, int]] = []
    reached = lower  # докуди дійшли, якщо цикл не обірветься

    for index, (span_from, to) in enumerate(spans):
        empty_run = 0
        fully_rejected_run = 0
        # Відома діра: не дробимо, інакше постійний 400 щодня палить 429-квоту.
        split_min = (
            STATEMENT_MAX_PERIOD_SECONDS if incremental and index
            else REJECT_SPLIT_MIN_SECONDS
        )
        while to > span_from:
            frm = max(to - STATEMENT_MAX_PERIOD_SECONDS, span_from)
            items, window_truncated, rejected = await _fetch_window_resilient(
                client, account, frm, to, page_limit, split_min
            )
            truncated = truncated or window_truncated
            # Stale-hold purge і coverage лише для прочитаного повністю.
            confirmed = [] if window_truncated else _subtract((frm, to), rejected)
            if any(end >= until for _, end in confirmed):
                until_confirmed = True
            total_added += store.add_records(  # checkpoint після вікна
                account, items,
                confirmed=confirmed,
                settled_before=now_ts - INCREMENTAL_OVERLAP_SECONDS,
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
            if not incremental and fully_rejected_run >= CONSECUTIVE_REJECTED_FLOOR:
                stop_reason = "reached_data_floor"
            elif not full and not incremental and empty_run >= empty_stop:
                stop_reason = "empty_stop"
            elif full and since_ts is None and empty_run >= full_empty_limit:
                stop_reason = "empty_stop"
            else:
                continue
            reached = to
            break
        if reached > lower:
            break

    if rejected_ranges and stop_reason == "reached_history_start":
        # До floor дійшли, але старіше — відбите банком, а не порожнє.
        stop_reason = "reached_data_floor"

    # Історія пройдена до `until`, якщо читали без since або дійшли до вже
    # пройденого. Інакше між ними діра, і synced_to не рухаємо. Відбиті банком
    # шматки видно в stats()["gaps"]. Банк не підтвердив `until` — це збій, а не
    # кінець історії: наступний crawl має спробувати знову.
    contiguous = (
        until_confirmed
        and (since_ts is None or (synced_to is not None and reached <= synced_to))
    )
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
    if stop_reason == "empty_stop":
        result["warning"] = (
            f"Старіше за {kyiv_day(reached)} не перевірено: зупинка на порожніх "
            "вікнах. Якщо в застосунку monobank є давніші операції, виклич "
            f"crawl_transactions з accounts='{account}', full=true, until={reached} і "
            "since=<дата першої операції>."
        )
    if truncated:
        result["possiblyTruncated"] = True
    if rejected_ranges:
        result["rejectedRanges"] = [
            {"dateFrom": f, "dateTo": t} for f, t in rejected_ranges
        ]
    return result
