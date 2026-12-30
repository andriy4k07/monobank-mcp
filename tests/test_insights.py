"""Аналітика поверх кешу: власні перекази, категорії, контрагенти, підписки,
порівняння місяців. NOW = 2025-12-17 21:33 за Києвом."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from monobank_mcp.cache import CacheStore
from monobank_mcp.ledger import find_own_transfers, is_refund
from monobank_mcp.server import create_server
from monobank_mcp.tools.common import (
    KYIV, Rates, convert_to, rate_lookup, to_units, to_uah,
)
from monobank_mcp.tools.insights import _period_of

from conftest import DAY, NOW, call_tool, make_client, make_config


@pytest.fixture
def store(tmp_path):
    store = CacheStore(str(tmp_path / "cache"))
    store.set_account("card", currency=980)
    store.set_account("usd", currency=840)
    store.set_account("fop", currency=980, iban="UA-FOP")
    store.save_currency_rates([
        {"currencyCodeA": 840, "currencyCodeB": 980, "rateCross": 40.0},
    ])
    return store


@pytest.fixture
def server(tmp_path):
    cfg = make_config(tmp_path)
    return create_server(cfg, client=make_client(cfg))


def at(day: str) -> int:
    return int(datetime.fromisoformat(f"{day}T12:00").replace(tzinfo=KYIV).timestamp())


_next_id = iter(range(10**6))


def put(store, account, time, amount, description="x", mcc=5411, **extra) -> str:
    """Запис із сумою в гривнях/доларах; повертає id."""
    tx_id = f"t{next(_next_id)}"
    store.add_records(account, [{
        "id": tx_id, "time": time, "amount": round(amount * 100),
        "description": description, "mcc": mcc, **extra,
    }])
    return tx_id


# --------------------------------------------------------- власні перекази


def test_own_transfer_pairs(store):
    out = put(store, "card", NOW, -500, mcc=4829)
    into = put(store, "fop", NOW + 3, 500, mcc=4829)
    # Валютний: у доларового рахунку та сама сума операції в гривні.
    uah = put(store, "card", NOW - DAY, -4000, mcc=4829,
              operationAmount=-400000, currencyCode=980)
    usd = put(store, "usd", NOW - DAY + 5, 100, mcc=4829,
              operationAmount=400000, currencyCode=980)
    assert find_own_transfers(store) == dict.fromkeys(
        [("card", out), ("fop", into), ("card", uah), ("usd", usd)], "pair"
    )


def test_not_own_transfers(store):
    put(store, "card", NOW, -500, mcc=5411)            # покупка
    put(store, "fop", NOW, 500, mcc=4829)              # випадковий збіг суми
    put(store, "card", NOW - 9 * DAY, -70, mcc=4829)   # понад добу
    put(store, "fop", NOW - 8 * DAY + 600, 70, mcc=4829)
    put(store, "card", NOW - 2 * DAY, -5, mcc=4829)    # той самий рахунок
    put(store, "card", NOW - 2 * DAY, 5, mcc=4829)
    put(store, "usd", NOW - 3 * DAY, -9, mcc=4829)     # різна валюта
    put(store, "card", NOW - 3 * DAY, 9, mcc=4829)
    assert find_own_transfers(store) == {}


def test_one_credit_matches_one_debit(store):
    first = put(store, "card", NOW, -500, mcc=4829)
    into = put(store, "fop", NOW + 1, 500, mcc=4829)
    put(store, "card", NOW + 60, -500, mcc=4829)  # такий самий, але людині
    assert find_own_transfers(store) == {("card", first): "pair", ("fop", into): "pair"}


def test_own_iban_links_slow_transfer(store):
    store.set_account("card", iban="UA-CARD")
    out = put(store, "fop", NOW, -900, mcc=4829, counterIban="UA-CARD")
    into = put(store, "card", NOW + 5 * 3600, 900, mcc=4829)
    assert find_own_transfers(store) == {("fop", out): "iban", ("card", into): "iban"}


async def test_analyze_excludes_own_transfers(store, server):
    put(store, "card", NOW, -500, mcc=4829)
    put(store, "fop", NOW, 500, mcc=4829)
    put(store, "card", NOW, -30)
    data = await call_tool(server, "analyze_spending")
    assert data["totals"] == {"totalIn": 0, "totalOut": -30, "net": -30}
    assert data["ownTransfersExcluded"] == 2
    # Друга половина на невибраному рахунку теж упізнається.
    data = await call_tool(server, "analyze_spending", {"accounts": "card"})
    assert data["totals"]["totalOut"] == -30
    data = await call_tool(server, "analyze_spending", {"include_own_transfers": True})
    assert data["totals"]["totalOut"] == -530
    rows = (await call_tool(server, "read_cache", {"mcc": "4829"}))["rows"]
    assert [r["ownTransfer"] for r in rows] == [True, True]


# --------------------------------------------------------------- категорії


async def test_category_rules(store, server):
    put(store, "card", NOW, -10, "СІЛЬПО №5")
    put(store, "card", NOW, -20, "Сільпо Кафе")
    await call_tool(server, "set_category_rule", {"pattern": " Сільпо ", "category": "Їжа"})
    rules = await call_tool(
        server, "set_category_rule", {"pattern": "сільпо кафе", "category": "Кава"}
    )
    assert rules == {"rules": {"сільпо": "Їжа", "сільпо кафе": "Кава"}}
    top = (await call_tool(server, "analyze_spending"))["top"]
    assert {g["group"]: g["sum"] for g in top} == {"Їжа": -10, "Кава": -20}
    found = await call_tool(server, "read_cache", {"query": "сільпо к"})
    assert [r["category"] for r in found["rows"]] == ["Кава"]

    await call_tool(server, "set_category_rule", {"pattern": "сільпо кафе", "category": ""})
    assert await call_tool(server, "list_category_rules") == {"rules": {"сільпо": "Їжа"}}
    with pytest.raises(ToolError):
        await call_tool(server, "set_category_rule", {"pattern": " ", "category": "x"})


# ------------------------------------------------------------- контрагенти


async def test_counterparties(store, server):
    put(store, "card", NOW - DAY, -100, "Переказ: Іван П.", 4829)
    put(store, "card", NOW, 30, "Від: Іван П.", 4829)
    put(store, "usd", NOW, -10, "Олена К.", 4829)
    put(store, "fop", NOW, 700, "Оплата", 5411, counterName="ТОВ Приклад")
    put(store, "card", NOW, -999, "Магазин")           # не переказ
    put(store, "card", NOW, -888, "Кава", counterName="Кав'ярня")  # покупка (F7)
    put(store, "fop", NOW, -50, "Рахунок 7", counterName="Постачальник",
        counterIban="UA00SUPPLIER")                    # оплата за реквізитами
    put(store, "card", NOW - 9 * DAY, -50, mcc=4829)   # між своїми
    put(store, "fop", NOW - 9 * DAY, 50, mcc=4829)
    data = await call_tool(server, "analyze_counterparties")
    assert [(p["name"], p["sent"], p["received"]) for p in data["top"]] == [
        ("ТОВ Приклад", 0, 700), ("Олена К.", 400, 0), ("Іван П.", 100, 30),
        ("Постачальник", 50, 0),
    ]
    assert data["top"][2]["net"] == -70
    data = await call_tool(server, "analyze_counterparties", {"query": "іван"})
    assert data["totalCounterparties"] == 1


# ----------------------------------------------------------------- підписки


def test_period_of_survives_one_skipped_payment():
    """F8: код обіцяв «один пропуск не заважає», але на коротких серіях
    (2–3 інтервали) один поганий проміжок зривав всю підписку
    (проба confirm2/probe_f8.py)."""
    t = 1700000000
    assert _period_of([t, t + 30 * DAY, t + 90 * DAY]) == "monthly"
    assert _period_of([t, t + 30 * DAY, t + 60 * DAY, t + 120 * DAY]) == "monthly"
    assert _period_of([t, t + 365 * DAY, t + 1095 * DAY]) == "yearly"
    # Довга серія терпить один довільний збій.
    assert _period_of([t + d * DAY for d in (0, 30, 60, 90, 130)]) == "monthly"
    # Багаторічна підписка не зникає через кілька збоїв (Apple, 45 платежів).
    times = [t]
    for i in range(44):
        times.append(times[-1] + (40 if i % 10 == 5 else 30) * DAY)
    assert _period_of(times) == "monthly"
    # Коротка — лише пропуск: випадкові покупки не підписка.
    assert _period_of([t, t + 29 * DAY, t + 36 * DAY]) is None
    assert _period_of([t, t + 60 * DAY, t + 120 * DAY]) is None
    assert _period_of([t, t + 730 * DAY]) is None
    # Два пропуски — уже не графік.
    assert _period_of([t, t + 30 * DAY, t + 60 * DAY, t + 120 * DAY,
                       t + 180 * DAY]) is None


async def test_recurring(store, server):
    # Ціна в доларах та сама, гривнева сума плаває за курсом, потім подорожчання.
    for day, uah, usd in (("2025-09-10", 400, 10), ("2025-10-10", 410, 10),
                          ("2025-11-10", 420, 10), ("2025-12-10", 500, 12)):
        put(store, "card", at(day), -uah, "Netflix",
            operationAmount=-usd * 100, currencyCode=840)
    for day in ("2024-11-20", "2025-11-20"):
        put(store, "card", at(day), -1200, "Домен")
    for day in ("2025-03-01", "2025-04-01", "2025-05-01"):
        put(store, "card", at(day), -99, "Стара підписка")
    # Дві підписки під одним описом розрізняються ціною.
    for month in ("10", "11", "12"):
        put(store, "card", at(f"2025-{month}-03"), -50, "Apple")
        put(store, "card", at(f"2025-{month}-15"), -70, "Apple")
    for day in range(1, 17, 3):
        put(store, "card", at(f"2025-12-{day:02d}"), -200, "Супермаркет")

    data = await call_tool(server, "find_recurring")
    rows = {(r["merchant"], r["price"]): r for r in data["recurring"]}
    assert set(rows) == {("Netflix", 12), ("Домен", 1200), ("Apple", 50), ("Apple", 70)}
    netflix = rows["Netflix", 12]
    assert (netflix["previousPrice"], netflix["priceChangedAt"]) == (10, "2025-12-10")
    assert netflix["nextExpected"] == "2026-01-09"
    assert rows["Apple", 50]["previousPrice"] is None
    assert rows["Домен", 1200]["monthlyUah"] == 100
    assert data["monthlyTotalUah"] == 500 + 100 + 50 + 70

    data = await call_tool(server, "find_recurring", {"include_inactive": True})
    old = next(r for r in data["recurring"] if r["merchant"] == "Стара підписка")
    assert old["active"] is False and old["nextExpected"] is None
    assert data["monthlyTotalUah"] == 720


# ------------------------------------------------------- порівняння місяців


async def test_compare_months(store, server):
    put(store, "card", at("2025-08-20"), -1, "початок кешу")
    for month in ("09", "10", "11"):
        put(store, "card", at(f"2025-{month}-05"), -100, "Магазин")
        put(store, "card", at(f"2025-{month}-06"), -100, "Магазин")
        put(store, "card", at(f"2025-{month}-25"), -900, "Магазин")
    put(store, "card", at("2025-12-05"), -600, "Магазин")
    put(store, "card", at("2025-12-06"), -40, "Таксі", 4121)

    # Грудень триває (17-те): платежі 25-го числа до порівняння не входять.
    data = await call_tool(server, "compare_months")
    assert data["month"] == "2025-12" and data["incomplete"] is True
    assert data["baselineMonths"] == ["2025-09", "2025-10", "2025-11"]
    assert data["total"] == {
        "current": 640, "average": 200, "change": 440, "changePercent": 220,
    }
    assert data["groups"][0]["change"] == 400
    assert data["groups"][1]["changePercent"] is None  # раніше таксі не було
    assert [u["amountUah"] for u in data["unusual"]] == [600]

    data = await call_tool(server, "compare_months", {"month": "2025-11"})
    assert data["incomplete"] is False
    # Серпень покрито не від початку — у середнє не входить.
    assert data["baselineMonths"] == ["2025-09", "2025-10"]
    assert data["total"]["change"] == 0

    data = await call_tool(server, "compare_months", {"month": "2025-08"})
    assert data["baselineMonths"] == [] and data["total"]["average"] is None
    with pytest.raises(ToolError):
        await call_tool(server, "compare_months", {"month": "2026-01"})
    with pytest.raises(ToolError):
        await call_tool(server, "compare_months", {"month": "2025-13"})


async def test_compare_baseline_narrowed_only_by_unfinished_account(store, server):
    """D-6: рахунок із недочитаною історією (syncedTo=null) звужує baseline, бо
    його нулі несправжні. Повністю завантажений — ні: до першої операції він
    справді нічого не витрачав."""
    for month in ("09", "10", "11"):
        put(store, "card", at(f"2025-{month}-05"), -100, "Магазин")
    put(store, "card", at("2025-08-20"), -100, "Магазин")  # oldest card
    put(store, "card", at("2025-12-05"), -100, "Магазин")
    # Другий рахунок: найстаріший запис 15 жовтня (надходження задає oldest),
    # витрата листопада — 10 USD = 400 ₴ за курсом фікстури.
    put(store, "usd", at("2025-10-15"), 50, "Поповнення")
    put(store, "usd", at("2025-11-05"), -10, "Магазин")

    data = await call_tool(server, "compare_months", {"accounts": "card,usd"})
    # Історію usd не дочитано: вересень і жовтень неповні — не в baseline.
    assert data["baselineMonths"] == ["2025-11"]
    # average = (100 card + 400 usd) / 1, а не (100*3 + 400) / 3 = 233.33.
    assert data["total"]["current"] == 100
    assert data["total"]["average"] == 500.0

    # Історію дочитано: старіших операцій немає, місяці повні.
    store.mark_crawled("usd", stop_reason="empty_stop", synced_to=NOW)
    data = await call_tool(server, "compare_months", {"accounts": "card,usd"})
    assert data["baselineMonths"] == ["2025-09", "2025-10", "2025-11"]
    assert data["total"]["average"] == 233.33  # (100 * 3 + 400) / 3

    # Без регресії: одиночний рахунок рахує власний oldest, як раніше.
    solo = await call_tool(server, "compare_months", {"accounts": "card"})
    assert solo["baselineMonths"] == ["2025-09", "2025-10", "2025-11"]
    assert solo["total"]["average"] == 100.0


# -------------------------------------------------------------- цілі копійки


def test_conversion_is_exact_and_rounds_half_up():
    lookup = rate_lookup([
        {"currencyCodeA": 840, "currencyCodeB": 980, "rateBuy": 41.3, "rateSell": 41.7},
        {"currencyCodeA": 978, "currencyCodeB": 980, "rateCross": 2.5},
    ])
    assert convert_to(-5000, 840, lookup) == -207500  # курс 41.5
    assert convert_to(1, 978, lookup) == 3  # 2.5 коп. -> від нуля, не banker's
    assert convert_to(-1, 978, lookup) == -3
    assert convert_to(83, 980, lookup, 840) == 2  # 83 / 41.5
    assert convert_to(100, 978, lookup, 840) == 6  # 250 / 41.5 = 6.02
    assert convert_to(True, 980, lookup) is None
    assert convert_to(100, 826, lookup) is None


async def test_many_small_sums_stay_exact(store, server):
    for _ in range(1000):
        put(store, "card", NOW, -0.1)
    data = await call_tool(server, "analyze_spending")
    assert data["totals"]["totalOut"] == -100.0
    assert data["top"][0]["sum"] == -100.0


# ----------------------------------------------------------- сумнівні перекази


def test_certain_pair_beats_possible(store):
    # Раніше списання не має забрати зарахування, що є впевненою парою пізнішого.
    early = put(store, "card", NOW - 3600, -500, mcc=4829)
    out = put(store, "card", NOW, -500, mcc=4829)
    into = put(store, "fop", NOW + 5, 500, mcc=4829)
    found = find_own_transfers(store)
    assert found == {("card", out): "pair", ("fop", into): "pair"}
    assert ("card", early) not in found


async def test_possible_transfer_is_not_excluded(store, server):
    put(store, "card", NOW - 3600, -70, mcc=4829)
    put(store, "fop", NOW, 70, mcc=4829)
    assert set(find_own_transfers(store).values()) == {"possible"}
    data = await call_tool(server, "analyze_spending")
    assert data["totals"] == {"totalIn": 70, "totalOut": -70, "net": 0}
    assert (data["ownTransfersExcluded"], data["possibleOwnTransfers"]) == (0, 2)
    rows = (await call_tool(server, "read_cache"))["rows"]
    assert [(r["ownTransfer"], r["transferMatch"]) for r in rows] == [(False, "possible")] * 2


# ------------------------------------------------------------ банківський текст


async def test_invisible_chars_removed_and_marked(store, server):
    dirty = "Ма\u200bга\u202eзин\U000e0041\ufeff"
    put(store, "card", NOW, -10, dirty)
    result = await server.call_tool("read_cache", {})
    text = result.content[0].text
    assert text.lstrip("{ \n").startswith('"untrustedText"')
    assert '"Магазин"' in text
    # У кеші текст лишається як є.
    assert store.load_account("card")[0]["description"] == dirty
    for name in ("analyze_spending", "analyze_counterparties", "find_recurring",
                 "compare_months", "get_financial_summary"):
        assert "untrustedText" in await call_tool(server, name), name


# ----------------------------------------------------------- підсумок місяця


def _no_strings(value) -> None:
    assert value is None or type(value) in (int, float), value


async def test_financial_summary(store, server, monkeypatch):
    put(store, "card", at("2025-08-20"), -1, "початок кешу")
    # D-6: syncedTo тут null, тож usd/fop теж мають сягати вересня, інакше
    # звузять baseline. Сума 0 ні на що не впливає.
    put(store, "usd", at("2025-08-20"), 0, "початок кешу")
    put(store, "fop", at("2025-08-20"), 0, "початок кешу")
    for month in ("09", "10", "11"):
        put(store, "card", at(f"2025-{month}-05"), -100, "Магазин")
    put(store, "card", at("2025-12-01"), 1000, "Зарплата", mcc=4829)
    put(store, "card", at("2025-12-05"), -300, "Магазин")
    put(store, "usd", at("2025-12-06"), -2.5, "Таксі", 4121)  # 100 грн
    put(store, "card", at("2025-12-07"), -500, mcc=4829)  # між своїми
    put(store, "fop", at("2025-12-07"), 500, mcc=4829)

    stats = store.stats()
    for entry in stats.values():
        entry.update(syncedTo=NOW - 100, lastCrawl="2025-12-01T00:00:00Z", gaps=[])
    stats["usd"]["syncedTo"] = NOW - 200
    stats["card"]["gaps"] = [
        {"dateFrom": at("2024-01-01"), "dateTo": at("2024-01-02")},  # поза періодом
        {"dateFrom": at("2025-10-01"), "dateTo": at("2025-10-02")},
    ]
    monkeypatch.setattr(CacheStore, "stats", lambda self: stats)

    data = await call_tool(server, "get_financial_summary")
    assert (data["month"], data["incomplete"]) == ("2025-12", True)
    assert (data["income"], data["expenses"], data["net"]) == (1000, 400, 600)
    assert data["savingsRatePercent"] == 60
    assert [(g["sum"], g["sharePercent"]) for g in data["topCategories"]] == [
        (300, 75), (100, 25),
    ]
    assert data["comparison"]["total"] == {
        "current": 400, "average": 100, "change": 300, "changePercent": 300,
    }
    assert data["comparison"]["biggestChanges"][0]["change"] == 200
    assert data["ownTransfersExcluded"] == 2 and data["possibleOwnTransfers"] == 0
    assert data["data"]["syncedTo"] == NOW - 200
    assert data["data"]["staleAccounts"] == ["card", "fop", "usd"]
    assert [g["dateFrom"] for g in data["data"]["gaps"]] == [at("2025-10-01")]
    assert len(data["data"]["warnings"]) == 3  # застарів, прогалини, немає курсу НБУ
    for value in (data["income"], data["expenses"], data["net"],
                  *data["comparison"]["total"].values(),
                  *(g["sum"] for g in data["topCategories"]),
                  data["recurring"]["monthlyTotalUah"]):
        _no_strings(value)


async def test_financial_summary_empty_cache(tmp_path):
    cfg = make_config(tmp_path)
    data = await call_tool(
        create_server(cfg, client=make_client(cfg)), "get_financial_summary"
    )
    assert (data["income"], data["expenses"], data["net"]) == (0, 0, 0)
    assert data["savingsRatePercent"] is None and data["topCategories"] == []
    assert data["data"]["syncedTo"] is None
    assert data["data"]["warnings"] == ["Кеш порожній: виклич crawl_transactions."]


def test_to_units_is_a_float():
    assert type(to_units(5)) is float and to_units(None) is None


async def test_summary_warns_about_failed_crawl(store, server):
    put(store, "card", NOW, -10)
    store.mark_crawled("card", stop_reason="error:RATE_LIMITED", synced_to=NOW)
    data = (await call_tool(server, "get_financial_summary"))["data"]
    assert any("обірвалося" in w for w in data["warnings"])


# --------------------------------------------------- курс НБУ на дату операції


async def test_conversion_uses_rate_of_transaction_day(store, server):
    # 00:30 за Києвом 2 грудня — у UTC ще 1 грудня.
    ts = int(datetime(2025, 12, 2, 0, 30, tzinfo=KYIV).timestamp())
    put(store, "usd", ts, -10)
    store.save_nbu_rates(840, {"2025-12-01": "50", "2025-12-02": "42.5"})
    data = await call_tool(server, "analyze_spending")
    assert data["totals"]["totalOut"] == -425
    assert data["transactionsAtLatestRate"] == 0
    # Новий поточний курс не змінює минулого.
    store.save_currency_rates([{"currencyCodeA": 840, "currencyCodeB": 980, "rateCross": 99.0}])
    assert (await call_tool(server, "analyze_spending"))["totals"]["totalOut"] == -425
    assert (await call_tool(server, "read_cache"))["rows"][0]["amountUah"] == -425

    put(store, "usd", ts + 5 * DAY, -1)  # дня немає — останній курс і позначка
    data = await call_tool(server, "analyze_spending")
    assert data["totals"]["totalOut"] == -524
    assert data["transactionsAtLatestRate"] == 1
    data = await call_tool(server, "analyze_spending", {"currency": 840})
    assert data["totals"]["totalOut"] == -11
    assert data["transactionsAtLatestRate"] == 0  # долар у долар: курс не потрібен


# ------------------------------------------------------------- повернення


@pytest.mark.parametrize("amount, description, mcc, expected", [
    (1, "Скасування. Магазин", 4829, True),
    (50, "Rozetka", 5732, True),
    (-50, "Rozetka", 5732, False),
    (50, "Від: Іван П.", 4829, False),
    (50, "Поповнення готівкою", 6011, False),
    (50, "Виграш", 7995, False),
    (50, "Невідомо", None, False),
    # F6: банк дає лише цілі MCC; сміття в полі — не повернення й не падіння.
    (50, "Rozetka", "5411", False),
    (50, "Rozetka", True, False),
    (50, "Rozetka", 5411.0, False),
])
def test_is_refund(amount, description, mcc, expected):
    assert is_refund({"amount": amount, "description": description, "mcc": mcc}) is expected


async def test_garbage_mcc_does_not_break_analytics(store, server):
    """F6: зарахування з mcc="5411" (рядок) валіло analyze_spending і
    get_financial_summary TypeError-ом у is_refund (проба confirm2/probe_f6.py)."""
    store.add_records("card", [{
        "id": "g1", "time": NOW, "amount": 150000, "mcc": "5411",
        "description": "Rozetka",
    }])
    data = await call_tool(server, "analyze_spending")
    assert data["totals"]["totalIn"] == 1500
    data = await call_tool(server, "get_financial_summary")
    assert (data["income"], data["refunds"]) == (1500, 0)


async def test_savings_rate_is_capped_when_refunds_exceed_expenses(store, server):
    """F14: повернення за торішню покупку давало «частку заощаджень» 140%."""
    put(store, "card", NOW, 1000, "Від: Іван П.", mcc=4829)
    put(store, "card", NOW, 500, "Скасування. Rozetka", mcc=5732)
    put(store, "card", NOW, -100, "Кава")
    data = await call_tool(server, "get_financial_summary")
    assert (data["net"], data["savingsRatePercent"]) == (1400, 100)


async def test_summary_separates_refunds_from_income(store, server):
    put(store, "card", NOW, 1000, "Від: Іван П.", mcc=4829)
    put(store, "card", NOW, -300, "Rozetka", mcc=5732)
    put(store, "card", NOW, 100, "Скасування. Rozetka", mcc=5732)
    data = await call_tool(server, "get_financial_summary")
    assert (data["income"], data["refunds"], data["expenses"], data["net"]) == (1000, 100, 300, 800)
    assert data["savingsRatePercent"] == 80
    data = await call_tool(server, "analyze_spending")
    assert data["totals"]["totalIn"] == 1100 and data["refunds"] == 100


# ------------------------------- фактичне списання (operationAmount) валютних


async def test_fx_uah_priced_rows_use_actual_settlement(store, server):
    """Гривневі операції на валютному рахунку: amountUah — фактичне списання
    з запису банку, а не конвертація за курсом.
    Підтверджено розробником персонального API 30.12.2026: «вже є
    operationAmount». Запис нижче рахує за фактичним курсом 44.50, хоча в
    кеші лежить знімок 40.0."""
    ts = at("2025-12-15")
    # $5.00 списано за ₴222.50 (фактичний курс 44.50) — гривнева номінація.
    put(store, "usd", ts, -5, "Магазин", operationAmount=-22250, currencyCode=980)
    # $10.00 — доларова операція: гривневої суми в записі немає, курс 40.0.
    put(store, "usd", ts, -10, "Steam", operationAmount=-1000, currencyCode=840)

    rows = {r["description"]: r for r in (await call_tool(server, "read_cache"))["rows"]}
    assert rows["Магазин"]["amountUah"] == -222.5
    assert rows["Магазин"]["rateSource"] == "operation"
    assert rows["Steam"]["amountUah"] == -400.0
    assert rows["Steam"]["rateSource"] == "rate"

    data = await call_tool(server, "analyze_spending", {"accounts": "usd"})
    assert data["totals"]["totalOut"] == -622.5
    # Фактичний рядок не «за останнім курсом», доларовий — так.
    assert data["transactionsAtLatestRate"] == 1


async def test_actual_settlement_falls_back_on_garbage(store, server):
    """Підозрілий operationAmount (0, протилежний знак, рядок) — запису не
    довіряємо: конвертація за курсом, як раніше."""
    ts = at("2025-12-15")
    put(store, "usd", ts, -10, "Нуль", operationAmount=0, currencyCode=980)
    put(store, "usd", ts + 60, -10, "Знав знак", operationAmount=44000, currencyCode=980)
    put(store, "usd", ts + 120, -10, "Не число", operationAmount="-44000", currencyCode=980)
    rows = {r["description"]: r for r in (await call_tool(server, "read_cache"))["rows"]}
    for name in ("Нуль", "Знав знак", "Не число"):
        assert rows[name]["amountUah"] == -400.0  # знімок 40.0
        assert rows[name]["rateSource"] == "rate"


async def test_counterparties_use_actual_settlement(store, server):
    """analyze_counterparties теж бере фактичне списання, а не курс."""
    put(store, "usd", at("2025-12-10"), -10, "Переказ: Іван П.", 4829,
        operationAmount=-42000, currencyCode=980)
    data = await call_tool(server, "analyze_counterparties", {"query": "іван"})
    ivan = data["top"][0]
    assert ivan["name"] == "Іван П." and ivan["sent"] == 420.0


def test_to_uah_sources_and_negate():
    rates = Rates(latest={980: Decimal(1), 840: Decimal("42")}, daily={})
    ts = at("2025-12-15")
    fx_uah = {"time": ts, "amount": -500, "operationAmount": -22250, "currencyCode": 980}
    assert to_uah(fx_uah, 840, rates) == (-22250, "operation")
    assert to_uah(fx_uah, 840, rates, negate=True) == (22250, "operation")
    fx_usd = {"time": ts, "amount": -500, "operationAmount": -500, "currencyCode": 840}
    assert to_uah(fx_usd, 840, rates) == (-21000, "rate")
    assert to_uah(fx_usd, 840, Rates(latest={}, daily={})) == (None, "none")
    # Гривневий рахунок — сума рахунку, а не operationAmount.
    assert to_uah({"time": ts, "amount": -500, "operationAmount": -999999,
                   "currencyCode": 980}, 980, rates) == (-500, "native")
    # Валютний рахунок без currencyCode — курсова конвертація.
    assert to_uah({"time": ts, "amount": -500, "operationAmount": -22250}, 840, rates) == (
        -21000, "rate")
