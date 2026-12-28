"""Тести crawler'а проти FakeBank — банку, що, як справжній, фільтрує за
періодом, віддає найновіші першими й обрізає відповідь до cap записів."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from monobank_mcp.cache import CacheStore
from monobank_mcp.config import HISTORY_FLOOR_TS, STATEMENT_MAX_PERIOD_SECONDS
from monobank_mcp.crawler import crawl_account

from conftest import DAY, NOW


def tx(tx_id: str, time: int, amount: int = -100, **extra) -> dict:
    return {"id": tx_id, "time": time, "amount": amount, "mcc": 5411, **extra}


class FakeBank:
    def __init__(self, txs=(), cap: int = 500) -> None:
        self.txs = list(txs)
        self.cap = cap
        self.calls: list[tuple[int, int]] = []

    async def get_statement(self, account, from_ts, to_ts):
        assert 0 <= from_ts < to_ts <= from_ts + STATEMENT_MAX_PERIOD_SECONDS
        self.calls.append((from_ts, to_ts))
        found = [t for t in self.txs if from_ts <= t["time"] <= to_ts]
        return sorted(found, key=lambda t: -t["time"])[: self.cap]


async def crawl(bank, store, **kwargs):
    kwargs.setdefault("empty_stop", 12)
    kwargs.setdefault("page_limit", bank.cap)
    return await crawl_account(bank, store, "acct", now_ts=NOW, **kwargs)


def ids(store) -> set[str]:
    return {r["id"] for r in store.load_account("acct")}


async def test_crawl_reaches_since(tmp_path):
    store = CacheStore(str(tmp_path))
    since = NOW - 40 * DAY
    border = NOW - STATEMENT_MAX_PERIOD_SECONDS
    # "border" лежить рівно на межі двох вікон — приходить двічі, лічиться раз.
    bank = FakeBank([tx("new", NOW - DAY), tx("border", border), tx("old", since + 10)])
    result = await crawl(bank, store, since_ts=since)
    assert result == {
        "account": "acct", "count": 3, "oldest": since + 10,
        "stopReason": "reached_since",
    }
    assert bank.calls == [(border, NOW), (since, border)]


async def test_crawl_empty_stop(tmp_path):
    bank = FakeBank()
    result = await crawl(bank, CacheStore(str(tmp_path)), empty_stop=3)
    assert result["stopReason"] == "empty_stop"
    assert result["count"] == 0
    assert len(bank.calls) == 3


async def test_crawl_full_ignores_empty_stop(tmp_path):
    since = NOW - 95 * DAY
    bank = FakeBank([tx("old", since + 5)])
    result = await crawl(
        bank, CacheStore(str(tmp_path)), since_ts=since, full=True, empty_stop=2
    )
    assert result["stopReason"] == "reached_since"
    assert result["count"] == 1
    assert len(bank.calls) == 4


@pytest.mark.parametrize("since", [None, -5])
async def test_crawl_full_stops_at_history_floor(tmp_path, since):
    """Регресія: full без since йшов до 1970 року й падав на від'ємному from."""
    bank = FakeBank([tx("a", NOW - DAY)])
    await crawl(bank, CacheStore(str(tmp_path)), full=True, since_ts=since)
    assert bank.calls[-1][0] == HISTORY_FLOOR_TS
    assert len(bank.calls) < 120


async def test_crawl_pages_through_full_responses(tmp_path):
    """Регресія: повний 7-денний зріз губив решту 31-денного вікна."""
    txs = [tx(f"n{i}", NOW - 60 - i * 900) for i in range(1200)]
    txs += [tx(f"o{i}", NOW - 14 * DAY - i * 10000) for i in range(100)]
    store = CacheStore(str(tmp_path))
    result = await crawl(FakeBank(txs), store, since_ts=NOW - 31 * DAY)
    assert result["count"] == 1300
    assert ids(store) == {t["id"] for t in txs}
    assert "possiblyTruncated" not in result


async def test_crawl_full_page_in_one_second_is_flagged(tmp_path):
    """Більше cap записів в одній секунді API не віддасть: позначка й рух далі."""
    txs = [tx(f"same{i}", NOW - DAY) for i in range(7)] + [tx("old", NOW - 2 * DAY)]
    store = CacheStore(str(tmp_path))
    result = await crawl(FakeBank(txs, cap=5), store, since_ts=NOW - 5 * DAY)
    assert result["possiblyTruncated"] is True
    assert "old" in ids(store)


async def test_crawl_replaces_settled_hold_and_drops_reversed(tmp_path):
    store = CacheStore(str(tmp_path))
    since = NOW - 5 * DAY
    await crawl(FakeBank([
        tx("settles", NOW - DAY, -1000, hold=True),
        tx("reversed", NOW - DAY, -500, hold=True),
        tx("plain", NOW - DAY, -7, hold=False),
    ]), store, since_ts=since)
    result = await crawl(
        FakeBank([tx("settles", NOW - DAY, -1043, hold=False)]), store, since_ts=since
    )
    assert result["count"] == 0  # нових немає, лише оновлення
    cached = {r["id"]: r["amount"] for r in store.load_account("acct")}
    # Звичайний запис не зникає, навіть якщо банк його раптом не повернув.
    assert cached == {"settles": -1043, "plain": -7}


async def test_crawl_keeps_holds_outside_window(tmp_path):
    store = CacheStore(str(tmp_path))
    store.add_records("acct", [tx("h", NOW - 9 * DAY, hold=True)])
    await crawl(FakeBank(), store, since_ts=NOW - 5 * DAY)
    assert ids(store) == {"h"}


async def test_crawl_marks_account(tmp_path):
    store = CacheStore(str(tmp_path))
    await crawl(FakeBank([tx("a", NOW - DAY)]), store)
    stats = store.stats()["acct"]
    assert (stats["count"], stats["stopReason"]) == (1, "empty_stop")
    assert stats["syncedTo"] == NOW
    assert stats["lastCrawl"]


# ------------------------------------------------------ докачування нового


async def test_second_crawl_reads_only_new(tmp_path):
    store = CacheStore(str(tmp_path))
    await crawl(FakeBank([tx("a", NOW - 200 * DAY)]), store)
    later = NOW + DAY
    bank = FakeBank([
        tx("a", NOW - 200 * DAY), tx("late", NOW - 10 * DAY), tx("new", NOW + 60),
    ])
    result = await crawl_account(
        bank, store, "acct", now_ts=later, empty_stop=12, page_limit=500
    )
    assert result["stopReason"] == "incremental"
    assert result["count"] == 2
    assert bank.calls == [(NOW - 30 * DAY, later)]  # один запит
    assert store.synced_to("acct") == later


async def test_long_pause_is_filled_despite_empty_windows(tmp_path):
    """empty_stop не діє на докачування: інакше між crawl'ами лишилась би діра."""
    store = CacheStore(str(tmp_path))
    store.mark_crawled("acct", stop_reason="empty_stop", synced_to=NOW - 200 * DAY)
    bank = FakeBank([tx("mid", NOW - 199 * DAY)])
    await crawl(bank, store, empty_stop=2)
    assert ids(store) == {"mid"}


async def test_partial_crawl_does_not_pretend_to_be_complete(tmp_path):
    store = CacheStore(str(tmp_path))
    # Лише частина історії: наступний crawl без since має прочитати все.
    await crawl(FakeBank(), store, since_ts=NOW - 5 * DAY)
    assert store.synced_to("acct") is None
    # Повна історія до NOW-100d, потім окремий шматок: між ними діра.
    store.mark_crawled("acct", stop_reason="empty_stop", synced_to=NOW - 100 * DAY)
    await crawl(FakeBank(), store, since_ts=NOW - 5 * DAY)
    assert store.synced_to("acct") == NOW - 100 * DAY
    # Шматок, що перекриває вже завантажене, діри не лишає.
    await crawl(FakeBank(), store, since_ts=NOW - 101 * DAY)
    assert store.synced_to("acct") == NOW


async def test_interrupted_crawl_is_not_marked_synced(tmp_path):
    class Broken(FakeBank):
        async def get_statement(self, account, from_ts, to_ts):
            if self.calls:
                raise RuntimeError("обрив")
            return await super().get_statement(account, from_ts, to_ts)

    store = CacheStore(str(tmp_path))
    with pytest.raises(RuntimeError):
        await crawl(Broken([tx("a", NOW - DAY)]), store)
    assert ids(store) == {"a"}  # перше вікно збережено
    assert store.synced_to("acct") is None


# ----------------------------------------------------------------- сховище


def test_legacy_json_cache_is_imported_once(tmp_path):
    accounts = tmp_path / "accounts"
    accounts.mkdir()
    (accounts / "acct.json").write_text(json.dumps(
        {"account": "acct", "records": [tx("a", NOW), tx("h", NOW - 1, hold=True)]}
    ), encoding="utf-8")
    (accounts / "broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "meta.json").write_text(json.dumps({"accounts": {"acct": {
        "currencyCode": 840, "lastCrawl": "2026-12-01T00:00:00Z", "stopReason": "empty_stop",
    }}}), encoding="utf-8")
    (tmp_path / "currency-snapshot.json").write_text(
        json.dumps({"fetchedAt": "x", "rates": [{"currencyCodeA": 840}]}), encoding="utf-8"
    )
    store = CacheStore(str(tmp_path))
    assert ids(store) == {"a", "h"}
    assert store.account_currency("acct") == 840
    assert store.load_currency_rates() == [{"currencyCodeA": 840}]
    assert store.synced_to("acct") is None  # старий кеш міг мати пропуски
    # Повторно не імпортується, а файли користувача лишаються на місці.
    store.add_records("acct", [], window=(NOW - 10, NOW + 10))
    assert ids(CacheStore(str(tmp_path))) == {"a"}
    assert (accounts / "acct.json").exists()


def test_failed_write_rolls_back(tmp_path):
    store = CacheStore(str(tmp_path))
    store.add_records("acct", [tx("h", NOW, hold=True)])
    with pytest.raises(TypeError):
        store.add_records("acct", [tx("x", NOW, bad=object())], window=(NOW - 9, NOW + 9))
    assert ids(store) == {"h"}


def test_parallel_writers_do_not_lose_records(tmp_path):
    def write(n):
        CacheStore(str(tmp_path)).add_records("acct", [tx(f"t{n}", NOW + n)])

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(40)))
    assert len(ids(CacheStore(str(tmp_path)))) == 40
