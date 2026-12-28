"""Аналітика поверх кешу: власні перекази, категорії, контрагенти, підписки,
порівняння місяців. NOW = 2025-12-17 21:33 за Києвом."""

from __future__ import annotations

from datetime import datetime

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from monobank_mcp.cache import CacheStore
from monobank_mcp.ledger import find_own_transfers
from monobank_mcp.server import create_server
from monobank_mcp.tools.common import KYIV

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
    assert find_own_transfers(store) == {
        ("card", out), ("fop", into), ("card", uah), ("usd", usd),
    }


def test_not_own_transfers(store):
    put(store, "card", NOW, -500, mcc=5411)            # покупка
    put(store, "fop", NOW, 500, mcc=4829)              # випадковий збіг суми
    put(store, "card", NOW - DAY, -70, mcc=4829)       # замало збігу в часі
    put(store, "fop", NOW - DAY + 600, 70, mcc=4829)
    put(store, "card", NOW - 2 * DAY, -5, mcc=4829)    # той самий рахунок
    put(store, "card", NOW - 2 * DAY, 5, mcc=4829)
    put(store, "usd", NOW - 3 * DAY, -9, mcc=4829)     # різна валюта
    put(store, "card", NOW - 3 * DAY, 9, mcc=4829)
    assert find_own_transfers(store) == set()


def test_one_credit_matches_one_debit(store):
    first = put(store, "card", NOW, -500, mcc=4829)
    into = put(store, "fop", NOW + 1, 500, mcc=4829)
    put(store, "card", NOW + 60, -500, mcc=4829)  # такий самий, але людині
    assert find_own_transfers(store) == {("card", first), ("fop", into)}


def test_own_iban_links_slow_transfer(store):
    store.set_account("card", iban="UA-CARD")
    out = put(store, "fop", NOW, -900, mcc=4829, counterIban="UA-CARD")
    into = put(store, "card", NOW + 5 * 3600, 900, mcc=4829)
    assert find_own_transfers(store) == {("fop", out), ("card", into)}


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
    put(store, "card", NOW - 9 * DAY, -50, mcc=4829)   # між своїми
    put(store, "fop", NOW - 9 * DAY, 50, mcc=4829)
    data = await call_tool(server, "analyze_counterparties")
    assert [(p["name"], p["sent"], p["received"]) for p in data["top"]] == [
        ("ТОВ Приклад", 0, 700), ("Олена К.", 400, 0), ("Іван П.", 100, 30),
    ]
    assert data["top"][2]["net"] == -70
    data = await call_tool(server, "analyze_counterparties", {"query": "іван"})
    assert data["totalCounterparties"] == 1


# ---------------------------------------------------------------- підписки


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
