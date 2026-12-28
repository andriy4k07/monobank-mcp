"""Тесты оконного crawler'а: нарезка вікон, зріз на межі page_limit (500/1000)
-> 7-денні підвікна, empty-stop, дедуплікація, зупинка за since/cursor."""

from __future__ import annotations

import pytest

from monobank_mcp.client import SafeError
from monobank_mcp.crawler import (
    crawl_account, merge_new, split_windows, subslice_windows,
)
from monobank_mcp.cache import CacheStore

from conftest import DAY, NOW

DAY_SECONDS = DAY


def tx(tx_id: str, time: int, amount: int = -100) -> dict:
    return {"id": tx_id, "time": time, "amount": amount, "mcc": 5411}


class FakeClient:
    """Клієнт-заглушка: сторінки за (account, from, to); що не задано — порожньо."""

    def __init__(self, pages=None, cursor=None, cursor_error=False) -> None:
        self.pages = pages or {}
        self.cursor = cursor or []
        self.cursor_error = cursor_error
        self.calls: list[tuple[str, int, int]] = []

    async def get_statement(self, account, from_ts, to_ts):
        self.calls.append((account, from_ts, to_ts))
        return list(self.pages.get((account, from_ts, to_ts), []))

    async def get_transactions_cursor(self):
        if self.cursor_error:
            raise SafeError("BANK_ERROR", "cursor недоступний")
        return list(self.cursor)


def page_items(prefix: str, time: int, n: int):
    return [tx(f"{prefix}-{i}", time) for i in range(n)]


# ------------------------------------------------------------- split_windows


def test_split_windows_basic():
    # 100 секунд по 30 -> 4 вікна, спадні, межі перекриваються на 1 с.
    assert split_windows(0, 100, 30) == [(70, 100), (40, 70), (10, 40), (0, 10)]


def test_split_windows_exact_multiple():
    assert split_windows(0, 60, 30) == [(30, 60), (0, 30)]


def test_split_windows_empty_and_invalid():
    assert split_windows(100, 100, 30) == []
    assert split_windows(200, 100, 30) == []
    assert split_windows(0, 100, 0) == []


def test_subslice_windows_31_days_gives_5_slices():
    slices = subslice_windows(0, 31 * DAY_SECONDS, days=7)
    assert len(slices) == 5
    assert all(to - frm <= 7 * DAY_SECONDS for frm, to in slices)
    # Спадаючий порядок: найновіше перше.
    assert slices[0][1] == 31 * DAY_SECONDS
    assert slices[-1] == (0, 3 * DAY_SECONDS)


# ------------------------------------------------------------------ merge_new


def test_merge_new_dedupes_by_id():
    seen = {"a"}
    fresh, seen = merge_new(seen, [tx("a", 1), tx("b", 2), tx("b", 2), tx("c", 3)])
    assert [i["id"] for i in fresh] == ["b", "c"]
    assert seen == {"a", "b", "c"}


# ------------------------------------------------------------- crawl_account


async def test_crawl_reaches_since(tmp_path):
    """Вікна по 31 доба назад, зупинка на 'since', oldest — час найстарішого."""
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    pages = {
        ("acct", NOW - 2682000, NOW): [tx("n1", NOW - DAY)],
        ("acct", since, NOW - 2682000): [tx("o1", since + 10)],
    }
    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since,
        empty_stop=12, page_limit=1000,
    )
    assert result["stopReason"] == "reached_since"
    assert result["count"] == 2
    assert result["oldest"] == since + 10
    assert not result.get("possiblyTruncated")
    # Два вікна: 31 доба + залишок до since.
    assert [(f, t) for (_a, f, t) in client.calls] == [
        (since, NOW - 2682000), (NOW - 2682000, NOW)
    ][::-1]


async def test_crawl_empty_stop(tmp_path):
    """Порожні вікна: зупинка після empty_stop послідовних порожніх."""
    store = CacheStore(str(tmp_path))
    client = FakeClient(cursor_error=True)  # нічого не повертає
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, empty_stop=3, page_limit=1000,
    )
    assert result["stopReason"] == "empty_stop"
    assert result["count"] == 0
    assert len(client.calls) == 3


async def test_crawl_full_ignores_empty_stop(tmp_path):
    """full=True крутить до since, попри порожні вікна."""
    store = CacheStore(str(tmp_path))
    since = NOW - 95 * DAY
    windows = split_windows(since, NOW, 2682000)
    oldest_window = windows[-1]
    pages = {("acct", *oldest_window): [tx("old", since + 5)]}
    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since, full=True,
        empty_stop=2, page_limit=1000,
    )
    assert result["stopReason"] == "reached_since"
    assert result["count"] == 1
    # 4 вікна по 31 доба (95 діб), незважаючи на empty_stop=2.
    assert len(client.calls) == 4


@pytest.mark.parametrize("page_limit", [500, 1000])
async def test_crawl_page_limit_edge_slices_to_7_days(tmp_path, page_limit):
    """Вікно рівно page_limit (500 і 1000 — обидві межі) -> 7-денні підвікна.

    500 — офіційна межа специфіки («не більше 500»), 1000 — гіпотетичний
    вищий real-cap: логіка однаково нарізає, підвікна < ліміту — без trunc.
    """
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    window_from = NOW - 2682000
    # Велике вікно «впирається» в ліміт (page_limit записів).
    pages = {("acct", window_from, NOW): page_items("w", NOW - DAY, page_limit)}
    # Підвікна по 7 діб — по 2 унікальні записи, жодне не на межі.
    for frm, to in subslice_windows(window_from, NOW, days=7):
        pages[("acct", frm, to)] = page_items(f"s{frm}", frm + 1, 2)
    pages[("acct", since, window_from)] = [tx("o1", since + 1)]

    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since,
        empty_stop=12, page_limit=page_limit,
    )
    assert not result.get("possiblyTruncated")
    # 5 підвікон по 2 записи = 10 унікальних + 1 зі старого вікна.
    assert result["count"] == 11
    widths = sorted({t - f for (_a, f, t) in client.calls if t - f <= 7 * DAY + 1})
    assert widths, "мають бути 7-денні підвікна"
    assert max(t - f for (_a, f, t) in client.calls) <= 2682000


async def test_crawl_over_page_limit_also_slices(tmp_path):
    """len == page_limit+1 теж дрібиться: безпечна межа '>=', а не '=='.

    Якщо реальний cap сервера вищий за MONOBANK_PAGE_LIMIT, сторінка
    > ліміту не повинна сприйматися як «не обрізана».
    """
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    window_from = NOW - 2682000
    # 11 записів при page_limit=10: '>=' має спрацювати, '==' — ні.
    pages = {("acct", window_from, NOW): page_items("w", NOW - DAY, 11)}
    for frm, to in subslice_windows(window_from, NOW, days=7):
        pages[("acct", frm, to)] = page_items(f"s{frm}", frm + 1, 2)
    pages[("acct", since, window_from)] = [tx("o1", since + 1)]

    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since,
        empty_stop=12, page_limit=10,
    )
    assert not result.get("possiblyTruncated")
    assert result["count"] == 11
    assert any(t - f == 7 * DAY for (_a, f, t) in client.calls), \
        "вікно понад ліміт має бути нарізане 7-денними підвікнами"


@pytest.mark.parametrize("page_limit", [500, 1000])
async def test_crawl_truncated_when_subslice_also_full(tmp_path, page_limit):
    """Підвікно теж на межі (500 і 1000) -> possiblyTruncated, рух до старіших вікон."""
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    window_from = NOW - 2682000
    pages = {("acct", window_from, NOW): page_items("w", NOW - DAY, page_limit)}
    # Кожне підвікно теж повертає page_limit — не розбирається.
    for frm, to in subslice_windows(window_from, NOW, days=7):
        pages[("acct", frm, to)] = page_items(f"s{frm}", frm + 1, page_limit)
    pages[("acct", since, window_from)] = [tx("o1", since + 1)]

    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since,
        empty_stop=12, page_limit=page_limit,
    )
    assert result["possiblyTruncated"] is True
    assert result["stopReason"] == "reached_since"
    # Перше підвікно (page_limit записів) -> break; старіше вікно все одно оброблено (+1).
    assert result["count"] == page_limit + 1


async def test_crawl_dedupe_across_windows(tmp_path):
    """Перекриття меж: однакові id у сусідніх вікнах не подвоюються."""
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    window_from = NOW - 2682000
    shared = [tx("dup-1", NOW - DAY), tx("dup-2", NOW - 2 * DAY)]
    pages = {
        ("acct", window_from, NOW): shared,
        ("acct", since, window_from): shared + [tx("uniq", since + 5)],
    }
    client = FakeClient(pages=pages, cursor_error=True)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=since,
        empty_stop=12, page_limit=1000,
    )
    assert result["count"] == 3
    assert store.stats()["accounts"]["acct"]["count"] == 3


async def test_crawl_uses_cursor_history_start(tmp_path):
    """Cursor задає початок історії: нижче oldest не крутимо."""
    store = CacheStore(str(tmp_path))
    oldest_time = NOW - 20 * DAY
    cursor = [{"account": "acct", "oldest": {"time": oldest_time, "id": "x"}}]
    pages = {("acct", oldest_time, NOW): [tx("a", NOW - DAY), tx("b", oldest_time + 1)]}
    client = FakeClient(pages=pages, cursor=cursor)
    result = await crawl_account(
        client, store, "acct", now_ts=NOW, empty_stop=12, page_limit=1000,
    )
    assert result["stopReason"] == "reached_history_start"
    assert result["count"] == 2
    # Жодного запиту нижче початку історії.
    assert min(f for (_a, f, _t) in client.calls) == oldest_time


async def test_crawl_checkpoints_to_disk(tmp_path):
    """Після crawl файли акаунта і meta.json існують з коректним лічильником."""
    import json
    import os

    store = CacheStore(str(tmp_path))
    pages = {("acct", NOW - 5 * DAY, NOW): [tx("a", NOW - DAY)]}
    client = FakeClient(pages=pages, cursor_error=True)
    await crawl_account(
        client, store, "acct", now_ts=NOW, since_ts=NOW - 5 * DAY,
        empty_stop=12, page_limit=1000,
    )
    path = os.path.join(str(tmp_path), "accounts", "acct.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    assert [r["id"] for r in data["records"]] == ["a"]
    with open(os.path.join(str(tmp_path), "meta.json"), encoding="utf-8") as f:
        meta = json.load(f)
    assert meta["accounts"]["acct"]["count"] == 1
    assert meta["accounts"]["acct"]["stopReason"] == "reached_since"
    assert meta["accounts"]["acct"]["lastCrawl"]
