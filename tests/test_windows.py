"""Тести crawler'а проти FakeBank — банку, що, як справжній, фільтрує за
періодом, віддає найновіші першими й обрізає відповідь до cap записів."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import SafeError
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


async def test_empty_stop_warning_leads_to_older_history(tmp_path):
    """Пауза, довша за ліміт вікон: crawl попереджає, а порада дочитує решту."""
    store = CacheStore(str(tmp_path))
    bank = FakeBank([tx("new", NOW - DAY), tx("old", NOW - 400 * DAY)])
    result = await crawl(bank, store, empty_stop=3)
    reached = bank.calls[-1][0]
    assert f"until={reached} " in result["warning"] and ids(store) == {"new"}

    result = await crawl(
        bank, store, full=True, until_ts=reached, since_ts=NOW - 410 * DAY
    )
    assert "warning" not in result and ids(store) == {"new", "old"}
    assert store.stats()["acct"]["gaps"] == [] and store.synced_to("acct") == NOW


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
    """Регресія: full ішов до 1970 року й падав на від'ємному from (стелю
    порожніх вікон для full-без-since тестує окремий тест нижче)."""
    bank = FakeBank([tx("a", NOW - DAY)])
    await crawl(bank, CacheStore(str(tmp_path)), full=True, since_ts=since,
                full_empty_limit=10**9)
    assert bank.calls[-1][0] == HISTORY_FLOOR_TS
    assert len(bank.calls) < 120


async def test_full_crawl_without_since_stops_at_empty_cap(tmp_path):
    """full без since більше не мелє 100+ порожніх вікон до 2017-го (live-лог
    #6): після стелі поспіль порожніх вікон — empty_stop."""
    bank = FakeBank([tx("a", NOW - DAY)])
    result = await crawl(bank, CacheStore(str(tmp_path)), full=True,
                         full_empty_limit=24)
    assert result["stopReason"] == "empty_stop"
    assert len(bank.calls) == 25  # вікно з даними + 24 поспіль порожні
    assert bank.calls[-1][0] > HISTORY_FLOOR_TS  # до floor не дійшли


async def test_full_with_since_ignores_empty_cap(tmp_path):
    """Стеля порожніх вікон — лише для full без since; з since межі задає
    сам користувач."""
    store = CacheStore(str(tmp_path))
    bank = FakeBank([tx("old", NOW - 200 * DAY)])
    result = await crawl(
        bank, store, full=True, since_ts=NOW - 300 * DAY, full_empty_limit=5,
    )
    assert result["stopReason"] == "reached_since"
    assert "old" in ids(store)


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


async def test_crawl_full_page_on_window_floor_is_flagged_truncated(tmp_path):
    """Регресія F1: 600 записів в одну секунду рівно на нижній межі вікна frm
    розривали гортання без possiblyTruncated — coverage мовчки закривав діру
    з втраченим хвостом (проба confirm2/probe_f1.py)."""
    since = NOW - 70 * DAY
    store = CacheStore(str(tmp_path))
    result = await crawl(
        FakeBank([tx(f"e{i}", since) for i in range(600)]), store, since_ts=since
    )
    assert result["possiblyTruncated"] is True
    assert len(store.load_account("acct")) == 500  # фізично загублені…
    # …але вікна без хвоста coverage не закриває: наступний crawl спробує знову.
    assert not any(f <= since < t for f, t in store.coverage("acct"))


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


# ------------------------------------------------- HTTP 400 на окремих вікнах


class RejectingBank(FakeBank):
    """Банк відхиляє HTTP 400 кожний запит, чий from_ts нижчий за before."""

    def __init__(self, txs=(), cap=500, *, before: int) -> None:
        super().__init__(txs, cap)
        self.before = before

    async def get_statement(self, account, from_ts, to_ts):
        if from_ts < self.before:
            raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400")
        return await super().get_statement(account, from_ts, to_ts)


async def test_crawl_survives_400_and_stops_at_data_floor(tmp_path):
    """Регресія live-логу (запуск #6): 400 на давньому вікні вбивав усю
    історію рахунку. Тепер — бінарне звуження, rejectedRanges і floor-stop."""
    data_floor = NOW - 300 * DAY
    bank = RejectingBank([tx("a", NOW - 10 * DAY), tx("b", NOW - 200 * DAY)],
                         before=data_floor)
    store = CacheStore(str(tmp_path))
    result = await crawl(bank, store, full=True)
    assert ids(store) == {"a", "b"}  # усе, що є над floor, докраулене
    assert result["stopReason"] == "reached_data_floor"
    assert "possiblyTruncated" not in result  # відмова — не обрізана сторінка
    rejected = result["rejectedRanges"]
    assert rejected, "відбиті діапазони мають бути зафіксовані"
    assert all(r["dateFrom"] >= HISTORY_FLOOR_TS for r in rejected)
    # Звуження ніколи не заходило нижче floor, а після двох повністю
    # відбитих вікон краул зупинився, а не крутився до 2017-го.
    assert min(f for f, _ in bank.calls) >= HISTORY_FLOOR_TS
    assert bank.calls[-1][0] > data_floor - 4 * STATEMENT_MAX_PERIOD_SECONDS


async def test_data_floor_is_located_and_rejected_ranges_are_exact(tmp_path):
    """T-02: межу історії знаходить _fetch_above_floor, відбите — без щілин."""
    floor = NOW - 80 * DAY
    window = STATEMENT_MAX_PERIOD_SECONDS
    bank = RejectingBank(
        [tx("a", NOW - 10 * DAY), tx("edge", floor + 2 * DAY)], before=floor
    )
    store = CacheStore(str(tmp_path))
    result = await crawl(bank, store)
    assert ids(store) == {"a", "edge"}
    assert result["stopReason"] == "reached_data_floor"
    found = store.coverage("acct")[0][0]
    assert floor <= found <= floor + 2 * DAY  # точність REJECT_SPLIT_MIN_SECONDS
    assert result["rejectedRanges"] == [
        {"dateFrom": NOW - 3 * window, "dateTo": found},
        {"dateFrom": NOW - 4 * window, "dateTo": NOW - 3 * window},
        {"dateFrom": NOW - 5 * window, "dateTo": NOW - 4 * window},
    ]


async def test_crawl_one_rejected_window_does_not_kill_history(tmp_path):
    """Один 400 посеред історії: діра локується й пропускається, старші
    вікна з даними доходять до кешу, stopReason — як без діри."""
    hole_from, hole_to = NOW - 60 * DAY, NOW - 58 * DAY

    class HoleBank(FakeBank):
        async def get_statement(self, account, from_ts, to_ts):
            if from_ts < hole_to and to_ts > hole_from:
                raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400")
            return await super().get_statement(account, from_ts, to_ts)

    bank = HoleBank([tx("new", NOW - DAY), tx("old", NOW - 100 * DAY)])
    store = CacheStore(str(tmp_path))
    result = await crawl(bank, store, since_ts=NOW - 110 * DAY)
    assert ids(store) == {"new", "old"}  # старші вікна не постраждали
    assert result["stopReason"] == "reached_since"
    assert any(
        r["dateFrom"] < hole_to and r["dateTo"] > hole_from
        for r in result["rejectedRanges"]
    ), "діра має бути зафіксована в rejectedRanges"


async def test_crawl_non_rejected_safeerror_still_propagates(tmp_path):
    """429/мережу звуження не лікує: SafeError летить догори як раніше."""
    class RateLimited(RejectingBank):
        async def get_statement(self, account, from_ts, to_ts):
            if self.calls:
                raise SafeError("RATE_LIMITED", "429 після спроб")
            return await super().get_statement(account, from_ts, to_ts)

    store = CacheStore(str(tmp_path))
    with pytest.raises(SafeError) as excinfo:
        await crawl(RateLimited([tx("a", NOW - DAY)], before=NOW - 300 * DAY), store)
    assert excinfo.value.code == "RATE_LIMITED"


# ---------------------------------- інкремент над відбитим 400-хвостом (F2/T-01)


class TailRejectBank(FakeBank):
    """Банк 400-ить кожне вікно, що зачіпає (reject_above, ...] — clock skew хоста
    чи регресія API (сцена confirm/probe_f2.py з QC-реєстру 28.12)."""

    def __init__(self, txs=(), cap: int = 500, *, reject_above: int) -> None:
        super().__init__(txs, cap)
        self.reject_above = reject_above
        self.rejected_calls = 0

    async def get_statement(self, account, from_ts, to_ts):
        if to_ts > self.reject_above:
            self.rejected_calls += 1
            raise SafeError("BANK_REJECTED_REQUEST", "HTTP 400 (хвіст відбитий)")
        return await super().get_statement(account, from_ts, to_ts)


def seed_covered(tmp_path, *, coverage_end: int) -> CacheStore:
    """Кеш після успішного краулу: coverage [(NOW-210d, coverage_end)] і
    synced_to=coverage_end — старі підтвердження вже є, хвіст ще ні."""
    store = CacheStore(str(tmp_path))
    store.add_records(
        "acct",
        [tx("old1", NOW - 200 * DAY), tx("old2", NOW - 60 * DAY)],
        confirmed=[(NOW - 210 * DAY, coverage_end)],
        settled_before=NOW,
    )
    store.mark_crawled("acct", stop_reason="empty_stop", synced_to=coverage_end)
    return store


async def test_incremental_all_400_tail_does_not_move_synced(tmp_path):
    """Регресія F2: інкремент, де банк відбиває 400 УСІ нові вікна, не повинен
    робити synced_to=now — інакше cache_status бреше про повну синхронізацію."""
    coverage_end = NOW - 35 * DAY
    store = seed_covered(tmp_path, coverage_end=coverage_end)
    result = await crawl(TailRejectBank(reject_above=coverage_end), store)
    assert result["count"] == 0
    assert result["stopReason"] == "incremental"
    assert result["rejectedRanges"], "400-хвіст має бути зафіксований"
    assert store.synced_to("acct") == coverage_end  # НЕ now


@pytest.mark.parametrize("mode", [{}, {"full": True}, {"since_ts": NOW - 60 * DAY}])
async def test_rejected_top_of_window_does_not_move_synced(tmp_path, mode):
    """Clock skew: годинник хоста на 10 хв попереду, банк відбиває лише верх
    вікна, а старішу частину віддає. synced_to=now приховав би останні ~2 доби."""
    synced = NOW - DAY
    store = seed_covered(tmp_path, coverage_end=NOW - 31 * DAY)
    store.mark_crawled("acct", stop_reason="incremental", synced_to=synced)
    bank = TailRejectBank(
        [tx("read", NOW - 10 * DAY), tx("today", NOW - 3600)], reject_above=NOW - 600
    )
    result = await crawl(bank, store, **mode)
    assert "read" in ids(store) and "today" not in ids(store)
    assert result["rejectedRanges"]
    assert store.synced_to("acct") == synced


async def test_incremental_empty_tail_still_moves_synced(tmp_path):
    """Регресія-захист: звичайний тихий інкремент («підтверджено порожньо»)
    мусить і далі рухати synced_to — 400-хвіст тут ні при чому."""
    store = seed_covered(tmp_path, coverage_end=NOW - 35 * DAY)
    result = await crawl(FakeBank(), store)
    assert result["stopReason"] == "incremental"
    assert store.synced_to("acct") == NOW


async def test_incremental_rejected_run_keeps_incremental_stop(tmp_path):
    """T-01: гард `not incremental` — інкремент на 2+ поспіль повністю відбитих
    вікнах лишає stopReason='incremental' (floor-stop — лише не-інкремент)
    і не крутиться нескінченно."""
    coverage_end = NOW - 70 * DAY
    store = seed_covered(tmp_path, coverage_end=coverage_end)
    bank = TailRejectBank(reject_above=coverage_end)
    result = await crawl(bank, store)
    assert result["stopReason"] == "incremental"  # не reached_data_floor
    assert len(bank.calls) + bank.rejected_calls < 100  # запити обмежені
    assert store.synced_to("acct") == coverage_end


async def test_incremental_hole_heal_below_top_does_not_move_synced(tmp_path):
    """Регресія F2 (case a3 проби recheck1 regress.py): той самий інкремент
    докачує відому діру ВСЕРЕДИНІ coverage, але банк 400-ить УСІ нові вікна
    над coverage_top. Підтвердження дірки нижче топу не доводить, що хвіст до
    `until` прочитаний: потрібне підтвердження самого `until`
    (crawler.py), тож synced_to лишається на старому місці."""
    coverage_top = NOW - 35 * DAY
    store = CacheStore(str(tmp_path))
    store.add_records(
        "acct",
        [tx("old1", NOW - 200 * DAY)],
        confirmed=[(NOW - 210 * DAY, NOW - 100 * DAY),
                   (NOW - 90 * DAY, coverage_top)],
        settled_before=NOW,
    )
    store.mark_crawled("acct", stop_reason="empty_stop", synced_to=coverage_top)
    bank = TailRejectBank([tx("hole", NOW - 95 * DAY)], reject_above=coverage_top)
    result = await crawl(bank, store)
    assert "hole" in ids(store)  # дірка все одно докачана
    assert result["count"] == 1
    assert result["stopReason"] == "incremental"
    assert result["rejectedRanges"], "400-хвіст має бути зафіксований"
    assert store.synced_to("acct") == coverage_top  # НЕ now: хвіст не прочитаний


async def test_reversed_hold_on_window_edge_is_dropped(tmp_path):
    """F4: холд рівно на нижній межі вікна не прибирався ніколи."""
    store = CacheStore(str(tmp_path))
    since = NOW - 5 * DAY
    await crawl(FakeBank([tx("edge", since, hold=True)]), store, since_ts=since)
    assert ids(store) == {"edge"}
    await crawl(FakeBank(), store, since_ts=since)
    assert ids(store) == set()


# ------------------------------------------- холди, проведені після 30 діб (F5)


async def crawl_at(bank, store, day: int) -> int:
    """Crawl у день NOW + day; повертає число запитів."""
    before = len(bank.calls)
    await crawl_account(
        bank, store, "acct", now_ts=NOW + day * DAY, empty_stop=12, page_limit=bank.cap
    )
    return len(bank.calls) - before


@pytest.mark.parametrize("settled", [
    {"id": "h", "time": NOW - DAY},        # той самий id і час, нова сума
    {"id": "s", "time": NOW + 60 * DAY},   # новий id: холд зникає з виписки
])
async def test_hold_settled_after_overlap_is_replaced(tmp_path, settled):
    store = CacheStore(str(tmp_path))
    old = tx("old", NOW - 40 * DAY)
    hold = tx("h", NOW - DAY, -10000, hold=True)
    for day in (0, 20, 40, 60):
        await crawl_at(FakeBank([old, hold]), store, day)
    assert store.coverage("acct")[-1][1] > hold["time"]  # холд уже під coverage
    bank = FakeBank([old, tx(amount=-12000, hold=False, **{"tx_id": settled["id"],
                                                          "time": settled["time"]})])
    await crawl_at(bank, store, 61)
    assert [(r["id"], r["hold"], r["amount"]) for r in store.load_account("acct")
            if r["id"] != "old"] == [(settled["id"], False, -12000)]
    assert store.stats()["acct"]["gaps"] == []
    # Холду більше немає — знову один запит на оновлення.
    assert await crawl_at(bank, store, 62) == 1


async def test_eternal_hold_does_not_cost_requests_forever(tmp_path):
    store = CacheStore(str(tmp_path))
    bank = FakeBank([tx("h", NOW - DAY, hold=True)])
    calls = [await crawl_at(bank, store, day) for day in range(0, 121)]
    assert max(calls[1:]) == 3   # холд до 90 діб: щонайбільше три вікна
    assert set(calls[90:]) == {1}


async def test_cancellation_hold_does_not_trigger_rereading(tmp_path):
    """Живий кеш 2026-12-28: «Скасування» банк віддає холдом і через 88 діб."""
    store = CacheStore(str(tmp_path))
    bank = FakeBank([tx("c", NOW - DAY, 100, hold=True, description="Скасування. Uklon")])
    calls = [await crawl_at(bank, store, day) for day in range(0, 60)]
    assert set(calls[1:]) == {1}
    # Справжній холд поруч зі скасуванням перечитування вмикає.
    store.add_records("acct", [tx("h", NOW, hold=True)])
    assert await crawl_at(bank, store, 60) == 2
    assert ids(store) == {"c"}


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
    store.add_records("acct", [], confirmed=[(NOW - 10, NOW + 10)])
    assert ids(CacheStore(str(tmp_path))) == {"a"}
    assert (accounts / "acct.json").exists()


def test_failed_write_rolls_back(tmp_path):
    store = CacheStore(str(tmp_path))
    store.add_records("acct", [tx("h", NOW, hold=True)])
    with pytest.raises(TypeError):
        store.add_records("acct", [tx("x", NOW, bad=object())], confirmed=[(NOW - 9, NOW + 9)])
    assert ids(store) == {"h"}


def test_parallel_writers_do_not_lose_records(tmp_path):
    def write(n):
        CacheStore(str(tmp_path)).add_records("acct", [tx(f"t{n}", NOW + n)])

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(write, range(40)))
    assert len(ids(CacheStore(str(tmp_path)))) == 40
