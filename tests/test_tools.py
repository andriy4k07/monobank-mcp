"""Тесты інструментів через публічний MCPServer.call_tool на фікстурах.

Мережі немає (MONOBANK_FIXTURES_DIR), часу теж справжнього немає: now/sleep
ін'єктовані (conftest.FakeClock). Суми нижче пораховані вручну від фікстур
(див. tests/make_fixtures.py): курс USD = 41.5.
"""

from __future__ import annotations

import csv
import json
import os
import shutil
from datetime import datetime, timezone

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from monobank_mcp.cache import CacheStore
from monobank_mcp.client import SafeError
from monobank_mcp.server import create_server
from monobank_mcp.tools.common import parse_bound, rate_lookup

from conftest import (
    DAY, NOW, FakeClock, FIXTURES_DIR, call_tool, make_client, make_config,
)

EXPECTED_TOOLS = {
    "get_client_info",
    "get_statement",
    "crawl_transactions",
    "get_currency_rates",
    "read_cache",
    "export_cache",
    "analyze_spending",
    "cache_status",
    "analyze_counterparties",
    "find_recurring",
    "compare_months",
    "get_financial_summary",
    "set_category_rule",
    "list_category_rules",
}


def build(tmp_path, *, page_limit=500):
    cfg = make_config(tmp_path, page_limit=page_limit)
    clock = FakeClock()
    client = make_client(cfg, clock)
    return create_server(cfg, client=client)


async def seed(tmp_path, *, page_limit=500, accounts="acct-uah-01,acct-usd-02"):
    """Сервер з заповненим кешем (crawl) і курсами."""
    server = build(tmp_path, page_limit=page_limit)
    rates = await call_tool(server, "get_currency_rates")
    assert rates["rates"][0]["pair"] == "USD/UAH"
    crawl = await call_tool(server, "crawl_transactions", {"accounts": accounts})
    return server, crawl


# ----------------------------------------------------------------- реєстрація


async def test_all_tools_registered(tmp_path):
    server = build(tmp_path)
    tools = await server.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool.title, tool.name
        assert tool.description, tool.name
        # Винятки: створює файл, змінює локальні правила категорій і crawl,
        # який пише історію на диск у кеш (D-8).
        assert tool.annotations.read_only_hint is (
            tool.name not in ("export_cache", "set_category_rule", "crawl_transactions")
        )


# ------------------------------------------------------- описи (QC 2026-12-28)


async def test_statement_description_matches_hour_tolerance(tmp_path):
    """D-4: локальна межа — STATEMENT_MAX_PERIOD_SECONDS = 31 доба + 1 година
    (config.py), тож опис інструмента має це казати, як і docs/tools-reference.md."""
    tools = {t.name: t for t in await build(tmp_path).list_tools()}
    desc = tools["get_statement"].description
    assert "не довше 31 доби" in desc
    assert "31 доба + 1 година" in desc


async def test_cache_status_description_matches_output(tmp_path):
    """D-7: вивід cache_status має булеве stale (tools/cache.py account_status)
    і lastCrawlAgeSeconds — текстової позначки 'fresh' у нього немає."""
    tools = {t.name: t for t in await build(tmp_path).list_tools()}
    desc = tools["cache_status"].description
    assert "fresh" not in desc
    assert "stale" in desc and "lastCrawlAgeSeconds" in desc


# ------------------------------------------------------------ get_client_info


async def test_client_info_masks_pii_by_default(tmp_path):
    server = build(tmp_path)
    data = await call_tool(server, "get_client_info")
    assert data["name"] == "Т. Т."
    account = data["accounts"][0]
    assert account["iban"].startswith("UA") and set(account["iban"][2:]) == {"*"}
    assert account["balanceMinor"] == 123456
    assert account["balance"] == 1234.56
    assert account["creditLimit"] == 20000.0
    assert account["currencySymbol"] == "₴"
    assert data["jars"][0]["title"] == "Запас"
    # Технічні поля та ПДн не повинні потрапляти у відповідь
    # (крім службових приміток amountNote/privacyNote).
    dumped = json.dumps(
        {k: v for k, v in data.items() if k not in ("amountNote", "privacyNote")},
        ensure_ascii=False,
    )
    assert "webHookUrl" not in dumped
    assert "permissions" not in dumped
    assert "clientId" not in dumped
    assert "Тестовий" not in dumped
    assert "SYNTHSEND" not in dumped


async def test_client_info_mask_only_from_config(tmp_path):
    """Маску знімає лише MONOBANK_MASK_PII, а не аргумент від моделі."""
    tools = {t.name: t for t in await build(tmp_path).list_tools()}
    assert "mask_pii" not in tools["get_client_info"].input_schema.get("properties", {})
    data = await call_tool(build(tmp_path), "get_client_info", {"mask_pii": False})
    assert data["name"] == "Т. Т."

    cfg = make_config(tmp_path, mask_pii=False)
    server = create_server(cfg, client=make_client(cfg))
    data = await call_tool(server, "get_client_info")
    assert data["name"] == "Тестовий Тест"
    assert data["accounts"][0]["iban"] == "UA000000000000000000000000001"


# ------------------------------------------------------------ get_statement


async def test_statement_window_ok(tmp_path):
    server = build(tmp_path)
    await call_tool(server, "get_client_info")  # звідси відома валюта рахунку
    data = await call_tool(
        server,
        "get_statement",
        {"account": "acct-uah-01", "from_date": str(NOW - 25 * DAY), "to_date": str(NOW)},
    )
    assert data["count"] == 24  # решта 6 записів старші за 25 діб
    assert data["possiblyTruncated"] is False
    assert data["olderRangeEnd"] is None
    salary = next(i for i in data["items"] if i["id"] == "tx-001")
    # Копійки -> одиниці: 5000000 коп. = 50000.00 грн.
    assert salary["amountMinor"] == 5000000
    assert salary["amount"] == 50000.0
    assert salary["amountUah"] == 50000.0
    assert salary["amountUnit"] == "UAH"


async def test_statement_full_page_is_flagged(tmp_path):
    """T-03: повна сторінка — possiblyTruncated і межа для продовження."""
    server = build(tmp_path, page_limit=24)
    data = await call_tool(server, "get_statement", {
        "account": "acct-uah-01",
        "from_date": str(NOW - 25 * DAY - 3600), "to_date": str(NOW),
    })
    assert data["count"] == 24 and data["possiblyTruncated"] is True
    assert data["olderRangeEnd"] == min(i["time"] for i in data["items"])


async def test_statement_foreign_account_not_found_without_statement_call(
    tmp_path, monkeypatch
):
    """D-3: чужий accountId — банк дає 400, а не 404, і ToolError подсказував би
    «Перевірте період». Рахунок ловиться ДО звернення до statement-ендпоінту:
    лічильник звернень (аналог FakeBank.calls) не здригається."""
    cfg = make_config(tmp_path)
    client = make_client(cfg, FakeClock())
    server = create_server(cfg, client=client)
    await call_tool(server, "get_client_info")  # звідси відомі рахунки
    statement_calls = []

    async def counting_statement(account, from_ts, to_ts):
        statement_calls.append((account, from_ts, to_ts))
        return []

    monkeypatch.setattr(client, "get_statement", counting_statement)
    with pytest.raises(ToolError) as excinfo:
        await call_tool(
            server,
            "get_statement",
            {
                "account": "ZZZ_no_such_account_0001",
                "from_date": str(NOW - 2 * DAY),
                "to_date": str(NOW),
            },
        )
    text = str(excinfo.value)
    assert "[NOT_FOUND] Рахунка немає серед ваших (id не знайдено в client-info)" in text
    assert "Перевірте період" not in text
    assert statement_calls == []
    # Валідний формат, але невідомий id — не INVALID_ACCOUNT, а саме NOT_FOUND.


async def test_statement_account_missing_from_cache_is_not_rejected(tmp_path):
    """Після рестарту client-info ще не читали, а в кеші є лише інший рахунок:
    новий власний рахунок не можна відхиляти як чужий."""
    cfg = make_config(tmp_path)
    CacheStore(cfg.cache_dir).mark_crawled(
        "acct-other", stop_reason="empty_stop", synced_to=NOW
    )
    server = create_server(cfg, client=make_client(cfg, FakeClock()))
    data = await call_tool(server, "get_statement", {
        "account": "acct-uah-01",
        "from_date": str(NOW - 2 * DAY), "to_date": str(NOW),
    })
    assert data["count"] > 0


async def test_statement_rejects_over_31_days(tmp_path):
    server = build(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        await call_tool(
            server,
            "get_statement",
            {"account": "acct-uah-01", "from_date": "2025-11-01", "to_date": str(NOW)},
        )
    assert "31" in str(excinfo.value)


async def test_statement_rejects_future(tmp_path):
    server = build(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        await call_tool(
            server,
            "get_statement",
            {"account": "acct-uah-01", "from_date": "2025-12-19", "to_date": "2025-12-20"},
        )
    assert "майбутнь" in str(excinfo.value)


async def test_statement_rejects_bad_dates(tmp_path):
    server = build(tmp_path)
    with pytest.raises(ToolError):
        await call_tool(
            server,
            "get_statement",
            {"account": "acct-uah-01", "from_date": "вчора", "to_date": str(NOW)},
        )
    with pytest.raises(ToolError):
        await call_tool(
            server,
            "get_statement",
            {"account": "acct-uah-01", "from_date": str(NOW), "to_date": str(NOW - 10)},
        )


# -------------------------------------------------- дати: int/мс замість рядка


def test_parse_bound_accepts_int_and_milliseconds():
    """Регресія логу 'rejected arguments [from_date, to_date] ×2': парсер
    приймає чисті unix-числа, а ≥10^11 — як мілісекунди (monobank віддає і так)."""
    assert parse_bound(NOW, "since", NOW) == NOW
    assert parse_bound(str(NOW), "until", NOW) == NOW
    assert parse_bound(NOW * 1000, "to_date", NOW) == NOW
    assert parse_bound(str(NOW * 1000), "until", NOW) == NOW


async def test_statement_int_and_iso_give_the_same_request(tmp_path):
    server = build(tmp_path)
    int_args = {
        "account": "acct-uah-01",
        "from_date": NOW - 25 * DAY, "to_date": NOW,
    }
    iso_args = {
        "account": "acct-uah-01",
        # NOW = 2025-12-17T19:33:20Z (conftest), тож ISO-варіант — той самий мить
        "from_date": "2025-11-22T19:33:20+00:00",
        "to_date": "2025-12-17T19:33:20+00:00",
    }
    ms_args = {
        "account": "acct-uah-01",
        "from_date": (NOW - 25 * DAY) * 1000, "to_date": NOW * 1000,
    }
    by_int = await call_tool(server, "get_statement", int_args)
    assert await call_tool(server, "get_statement", iso_args) == by_int
    assert await call_tool(server, "get_statement", ms_args) == by_int
    assert by_int["from"] == NOW - 25 * DAY and by_int["to"] == NOW


async def test_analyze_and_crawl_accept_int_dates(tmp_path):
    server, _ = await seed(tmp_path)
    by_int = await call_tool(
        server, "analyze_spending", {"since": NOW - 2 * DAY, "until": NOW}
    )
    by_str = await call_tool(
        server, "analyze_spending", {"since": str(NOW - 2 * DAY), "until": str(NOW)}
    )
    assert by_int == by_str


async def test_date_params_schema_admits_integers(tmp_path):
    """Схема MCP не повинна відхиляти чисті int (live-лог ×2 rejected)."""
    tools = {t.name: t for t in await build(tmp_path).list_tools()}
    expected = {
        "get_statement": ("from_date", "to_date"),
        "crawl_transactions": ("since", "until"),
        "analyze_spending": ("since", "until"),
        "read_cache": ("since", "until"),
        "analyze_counterparties": ("since", "until"),
    }
    for name, params in expected.items():
        for param in params:
            schema = json.dumps(tools[name].input_schema["properties"][param])
            assert "integer" in schema, (name, param, schema)


# --------------------------------------------------------- get_currency_rates


async def test_currency_rates_official_shape_and_cached(tmp_path):
    """Офіційна форма CurrencyInfo: коди + alpha, pair, date unix+ISO Kyiv."""
    cfg = make_config(tmp_path)
    server = create_server(cfg, client=make_client(cfg, FakeClock()))
    data = await call_tool(server, "get_currency_rates")
    usd = next(r for r in data["rates"] if r["currencyCodeA"] == 840)
    assert usd == {
        "currencyCodeA": 840,
        "currencyCodeB": 980,
        "currencyA": "USD",
        "currencyB": "UAH",
        "pair": "USD/UAH",
        "date": 1766000000,
        # 1766000000 = 2025-12-17T19:33:20Z = 21:33:20 за EET (UTC+2, зима)
        "dateIso": "2025-12-17T21:33:20+02:00",
        "rateBuy": 41.3,
        "rateSell": 41.7,
    }
    # GBP-пару monobank віддає лише через rateCross — buy/sell лишаються None.
    gbp = next(r for r in data["rates"] if r["currencyCodeA"] == 826)
    assert gbp["rateCross"] == 52.1 and gbp["rateBuy"] is None
    assert gbp["pair"] == "GBP/UAH"
    # Невідомий код: alpha-мітки немає, залишаються лише числа.
    unknown = next(r for r in data["rates"] if r["currencyCodeA"] == 986)
    assert unknown["currencyA"] is None and unknown["pair"] == "986/UAH"
    assert data["ignoredEntries"] == 0
    assert CacheStore(cfg.cache_dir).load_currency_rates() == data["rates"]


# Приватівський формат (ПриватБанк API), помилково вважався monobank-ним.
PRIVAT_STYLE_ROWS = [
    {
        "cCode": 840,
        "cName": "Долар США",
        "cBuy": 41.3,
        "cSell": 41.7,
        "cRate": 41.5,
        "rateDate": 1766000000,
    },
    {
        "cCode": 978,
        "cName": "Євро",
        "cBuy": 48.0,
        "cSell": 48.4,
        "cRate": 48.2,
        "rateDate": 1766000000,
    },
]


async def test_privat_shape_rejected_official_usd_pair_converts(tmp_path):
    """Регресія (bug: monobank парсився як ПриватБанк).

    1) На офіційному знімку read_cache конвертує USD/UAH через rateBuy/rateSell.
    2) Записи приватівської форми (cCode/cBuy/cSell/cRate/rateDate) парсер
       ігнорує повністю: жодних рядків-«тихих null», жодного курсу в lookup,
       а конвертація дає None/skip, а не 0 чи хибне значення.
    """
    # 1) Офіційний знімок -> read_cache рахує amountUah для USD-пар.
    server, _ = await seed(tmp_path)
    rows = await call_tool(server, "read_cache", {"accounts": "acct-usd-02"})
    steam = next(r for r in rows["rows"] if r["id"] == "usd-002")
    # -50.00 USD * середнє(41.3, 41.7) = -2075.00 грн.
    assert steam["amountUah"] == -2075.0

    # 2) Той самий кеш, але курси — приватівської форми.
    privat_fixtures = tmp_path / "privat-fixtures"
    shutil.copytree(FIXTURES_DIR, privat_fixtures)
    with open(
        os.path.join(str(privat_fixtures), "currency.json"), "w", encoding="utf-8"
    ) as f:
        json.dump(PRIVAT_STYLE_ROWS, f, ensure_ascii=False)
    cfg = make_config(tmp_path)
    cfg.fixtures_dir = str(privat_fixtures)
    server2 = create_server(cfg, client=make_client(cfg, FakeClock()))
    data = await call_tool(server2, "get_currency_rates")
    assert data["rates"] == []  # без тихих null-рядків
    assert data["ignoredEntries"] == 2
    # Кешований знімок перезаписано порожнім: курс до USD розв'язується в None.
    snapshot = CacheStore(cfg.cache_dir).load_currency_rates()
    assert rate_lookup(snapshot) == {980: 1.0}
    usd_rows = await call_tool(server2, "read_cache", {"accounts": "acct-usd-02"})
    assert all(r["amountUah"] is None for r in usd_rows["rows"])
    ana = await call_tool(server2, "analyze_spending")
    assert ana["transactionsSkippedNoRate"] == 4  # усі 4 записи USD-рахунку


# ------------------------------------------------------------ crawl + cache


async def test_crawl_all_and_read_cache(tmp_path):
    server, crawl = await seed(tmp_path)
    by_account = {a["account"]: a for a in crawl["accounts"]}
    assert by_account["acct-uah-01"]["count"] == 30
    assert by_account["acct-usd-02"]["count"] == 4
    assert by_account["acct-uah-01"]["stopReason"] == "empty_stop"

    rows = await call_tool(
        server, "read_cache", {"direction": "expense", "mcc": "5411"}
    )
    assert rows["totalMatched"] == 1
    grocery = rows["rows"][0]
    assert grocery["description"] == "Магазин Приклад"
    assert grocery["amount"] == -2500.0
    assert grocery["amountMinor"] == -250000
    assert grocery["category"] == "Продуктові магазини, супермаркети"

    income = await call_tool(server, "read_cache", {"direction": "income"})
    # Зарплата UAH + 2 надходження USD.
    assert income["totalMatched"] == 3
    assert income["rows"][0]["id"] == "tx-001"  # sort=time: найновіший

    limited = await call_tool(server, "read_cache", {"limit": 2})
    assert limited["count"] == 2 and limited["totalMatched"] == 34

    by_amount = await call_tool(
        server, "read_cache", {"direction": "expense", "sort": "amount"}
    )
    assert by_amount["rows"][0]["description"] == "Магазин Приклад"

    multi_mcc = await call_tool(server, "read_cache", {"mcc": "5411,5812"})
    assert multi_mcc["totalMatched"] == 2

    usd_rows = await call_tool(server, "read_cache", {"accounts": "acct-usd-02"})
    steam = next(r for r in usd_rows["rows"] if r["id"] == "usd-002")
    # -50.00 USD * 41.5 = -2075.00 грн.
    assert steam["amount"] == -50.0
    assert steam["amountUah"] == -2075.0

    with pytest.raises(ToolError):
        await call_tool(server, "read_cache", {"accounts": "acct-немає"})


async def test_crawl_big_window_page_limit(tmp_path):
    """Вікно рівно page_limit -> дочитування, усі записи на місці."""
    server, crawl = await seed(
        tmp_path, page_limit=10, accounts="acct-big-01"
    )
    result = crawl["accounts"][0]
    assert result["count"] == 10
    assert "possiblyTruncated" not in result
    assert crawl["pageLimit"] == 10


async def test_crawl_unknown_account_rejected(tmp_path):
    server = build(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        await call_tool(server, "crawl_transactions", {"accounts": "acct-нет"})
    assert "acct-нет" in str(excinfo.value)


async def test_crawl_since_after_until_rejected(tmp_path):
    """F12: since > until — зрозуміла ToolError замість мовчазного порогу краулу."""
    server = build(tmp_path)
    with pytest.raises(ToolError) as excinfo:
        await call_tool(
            server, "crawl_transactions",
            {"since": str(NOW - DAY), "until": str(NOW - 10 * DAY)},
        )
    message = str(excinfo.value).lower()
    assert "since" in message and "until" in message


async def test_crawl_full_wires_full_empty_stop(tmp_path):
    """full без since зупиняється на стелі MONOBANK_FULL_EMPTY_STOP (wiring
    cfg -> crawl_account), а не мелє вікна до 2017-го."""
    cfg = make_config(tmp_path)
    cfg.full_empty_stop = 3
    client = make_client(cfg, FakeClock())
    calls: list[tuple[int, int]] = []
    original = client.get_statement

    async def counting(account, from_ts, to_ts):
        calls.append((from_ts, to_ts))
        return await original(account, from_ts, to_ts)

    client.get_statement = counting
    data = await call_tool(
        create_server(cfg, client=client),
        "crawl_transactions", {"accounts": "acct-uah-01", "full": True},
    )
    assert data["accounts"][0]["stopReason"] == "empty_stop"
    assert len(calls) == 1 + 3  # вікно з 30 записами + стеля з 3 порожніх


# ---------------------------------------------------------------- export_cache


async def test_export_json_csv_and_traversal(tmp_path):
    server, _ = await seed(tmp_path)

    exported = await call_tool(server, "export_cache", {"format": "json"})
    assert exported["rows"] == 34
    assert os.path.isfile(exported["path"])
    cfg_export_dir = os.path.realpath(str(tmp_path / "exports"))
    assert exported["path"].startswith(cfg_export_dir)
    with open(exported["path"], encoding="utf-8") as f:
        payload = json.load(f)
    assert len(payload) == 34

    csv_out = await call_tool(
        server, "export_cache", {"format": "csv", "path": "vitraty.csv"}
    )
    assert csv_out["rows"] == 34
    with open(csv_out["path"], encoding="utf-8-sig") as f:
        header = f.readline().strip()
    assert header.startswith("id,account,time")

    # Наявний файл не перезаписується.
    with pytest.raises(ToolError, match="уже існує"):
        await call_tool(server, "export_cache", {"path": "vitraty.csv"})

    for bad_path in ("../evil.json", "sub/dir/x.json", "/tmp/evil.json", ".."):
        with pytest.raises(ToolError):
            await call_tool(
                server, "export_cache", {"format": "json", "path": bad_path}
            )
    with pytest.raises(ToolError):
        await call_tool(
            server, "export_cache", {"format": "json", "path": "wrong.csv"}
        )


async def test_export_path_allowlist_blocks_traversal_and_absolute(tmp_path):
    """Allowlist export_cache: ../, абсолютні, Windows-style та control-шляхи — відхилені.

    Жоден відхилений path не повинен створити файл поза export_dir (і взагалі
    поза межами дозволених імен), а дозволене simple-name — записатися.
    """
    server, _ = await seed(tmp_path)
    export_dir = os.path.realpath(str(tmp_path / "exports"))

    evil_paths = [
        "../evil.json",                 # вихід на рівень вгору
        "../../evil.json",              # глибший вихід
        "a/../b/evil.json",             # прихований вихід усередині шляху
        "/etc/passwd.json",             # абсолютний POSIX
        "/tmp/evil.json",               # абсолютний POSIX
        "..\\evil.json",                # Windows-трaversал
        "C:\\evil.json",                # абсолютний Windows зі диском
        "\\\\server\\share\\x.json",    # UNC
        "dir/",                         # каталог замість імені
        "..",                           # сам вихід
        "x\ny.json",                    # newline у імені
        "nul\x00.json",                 # NUL
        "a:b.json",                     # роздільник диска/ потоку Windows
    ]
    for bad in evil_paths:
        with pytest.raises(ToolError, match="path"):
            await call_tool(server, "export_cache", {"format": "json", "path": bad})

    # Після всіх спроб поза export_dir нічого не з'явилося.
    outside = [
        p for p in ("/tmp/evil.json", "/etc/passwd.json",
                    os.path.join(str(tmp_path), "evil.json"))
        if os.path.exists(p)
    ]
    assert outside == []

    # Дозволене просте ім'я пишається всередині export_dir.
    ok = await call_tool(
        server, "export_cache", {"format": "json", "path": "ok_report.json"}
    )
    assert os.path.isfile(ok["path"])
    assert os.path.realpath(ok["path"]).startswith(export_dir + os.sep)


# ----------------------------------------------------------- analyze_spending


async def test_analyze_totals_hand_computed(tmp_path):
    server, _ = await seed(tmp_path)
    data = await call_tool(server, "analyze_spending", {"group_by": "category", "top": 5})
    totals = data["totals"]
    # Вручну (див. make_fixtures): in = 50000 + 125*41.5; out = -7350 - 60*41.5.
    assert totals["totalIn"] == 55187.5
    assert totals["totalOut"] == -9840.0
    assert totals["net"] == 45347.5
    top = data["top"]
    assert top[0] == {
        "group": "Перекази грошей, онлайн-банкінг",
        "count": 24,
        "sum": -3000.0,
    }
    assert top[1]["group"] == "Продуктові магазини, супермаркети"
    assert top[1]["sum"] == -2500.0

    day = await call_tool(
        server,
        "analyze_spending",
        {"group_by": "day", "since": str(NOW - 2 * DAY), "until": str(NOW)},
    )
    # День NOW-1d: Магазин Приклад (-2500) + Кафе Приклад (-150).
    day_1 = day["top"][0]
    assert day_1["sum"] == -2650.0
    assert day_1["count"] == 2

    usd = await call_tool(server, "analyze_spending", {"currency": 840})
    # -7350 грн / 41.5 - 60 USD ≈ -237.11.
    assert usd["totals"]["totalOut"] == pytest.approx(-237.11, abs=0.5)

    with pytest.raises(ToolError):
        await call_tool(server, "analyze_spending", {"group_by": "week"})
    with pytest.raises(ToolError):
        await call_tool(server, "analyze_spending", {"currency": 398})


# ---------------------------------------------------------------- cache_status


async def test_cache_status(tmp_path):
    server, _ = await seed(tmp_path)
    status = await call_tool(server, "cache_status")
    assert status["empty"] is False
    assert status["cacheDir"] == str(tmp_path / "cache")
    account = status["accounts"]["acct-uah-01"]
    assert account["count"] == 30
    assert account["oldest"] < account["newest"]
    assert account["stale"] is False  # віртуальний 'зараз' = час фікстур
    assert status["accounts"]["acct-usd-02"]["currencyCode"] == 840


async def test_cache_status_empty(tmp_path):
    server = build(tmp_path)
    status = await call_tool(server, "cache_status")
    assert status["empty"] is True
    assert status["accounts"] == {}


# -------------------------------------------------------------------- prompts


async def test_prompts_registered(tmp_path):
    server = build(tmp_path)
    prompts = await server.list_prompts()
    names = {p.name for p in prompts}
    assert {"audit_vitrat", "ohliad_balanu"} <= names
    messages = await server.get_prompt("audit_vitrat", {"month": "2025-12"})
    text = messages.messages[0].content.text
    assert "crawl_transactions" in text and "analyze_spending" in text


# ------------------------------------------------------------ регресії рев'ю


def test_parse_bound_uses_kyiv_day():
    def iso(value, boundary):
        ts = parse_bound(value, boundary, NOW)
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    # Літо UTC+3, зима UTC+2.
    assert iso("2026-07-01", "since") == "2026-06-30 21:00:00"
    assert iso("2026-07-31", "until") == "2026-07-31 20:59:59"
    assert iso("2026-12-31", "to_date") == "2026-12-31 21:59:59"
    assert iso("2026-12-31T10:00:00", "until") == "2026-12-31 08:00:00"


async def test_statement_to_date_today_is_clamped_to_now(tmp_path):
    data = await call_tool(build(tmp_path), "get_statement", {
        "account": "acct-uah-01", "from_date": "2025-12-17", "to_date": "2025-12-17",
    })
    assert data["to"] == NOW


async def test_statement_uses_account_currency(tmp_path):
    server = build(tmp_path)
    args = {
        "account": "acct-usd-02",
        "from_date": str(NOW - 25 * DAY), "to_date": str(NOW),
    }
    await call_tool(server, "get_currency_rates")
    unknown = (await call_tool(server, "get_statement", args))["items"][0]
    assert unknown["currencyCode"] is None and unknown["amountUah"] is None
    await call_tool(server, "get_client_info")
    known = (await call_tool(server, "get_statement", args))["items"][0]
    assert known["currencyCode"] == 840
    assert known["amountUah"] == pytest.approx(known["amount"] * 41.5)


async def test_analyze_month_is_kyiv_month(tmp_path):
    server = build(tmp_path)
    store = CacheStore(str(tmp_path / "cache"))
    # 2025-10-31T22:30Z — це вже 1 листопада, 00:30 за Києвом.
    store.add_records("a", [{"id": "x", "time": 1761949800, "amount": -100}])
    store.set_account("a", currency=980)
    data = await call_tool(server, "analyze_spending", {"group_by": "month"})
    assert data["top"][0]["group"] == "2025-11"


async def test_export_csv_neutralizes_formula(tmp_path):
    server = build(tmp_path)
    store = CacheStore(str(tmp_path / "cache"))
    store.add_records("a", [
        {"id": "x", "time": NOW, "amount": -100, "description": "=HYPERLINK(1)"},
    ])
    store.set_account("a", currency=980)
    out = await call_tool(server, "export_cache", {"path": "f.csv"})
    with open(out["path"], encoding="utf-8-sig", newline="") as f:
        row = next(csv.DictReader(f))
    assert row["description"] == "'=HYPERLINK(1)"
    assert row["amount"] == "-1.0"  # числа не чіпаємо


@pytest.mark.parametrize(("code", "second"), [
    ("NOT_FOUND", "ok"), ("RATE_LIMITED", "skipped"),
])
async def test_crawl_error_keeps_other_accounts(tmp_path, code, second):
    """Помилка одного рахунку не губить решту; ФОП завантажується разом з усіма."""
    cfg = make_config(tmp_path)
    client = make_client(cfg)

    async def info():
        client.known_accounts.update(bad={"currencyCode": 840}, fop={"currencyCode": 980})
        return {"accounts": [
            {"id": "bad", "type": "black"}, {"id": "fop", "type": "fop"},
        ]}

    async def statement(account, from_ts, to_ts):
        if account == "bad":
            raise SafeError(code, "збій")
        return [{"id": "f1", "time": from_ts + 1, "amount": 5}]

    client.get_client_info, client.get_statement = info, statement
    data = await call_tool(
        create_server(cfg, client=client),
        "crawl_transactions", {"since": str(NOW - DAY)},
    )
    bad, fop = data["accounts"]
    assert code in bad["error"]
    assert (fop.get("count") == 1) if second == "ok" else ("SKIPPED" in fop["error"])
    # Валюта збережена, хоча crawl рахунку обірвався.
    assert CacheStore(cfg.cache_dir).account_currency("bad") == 840


# ---------------------------------- обірваний акаунт: чекпоінти й чесна meta


async def test_mid_account_429_keeps_checkpoints_without_tool_error(tmp_path):
    """P2-6 (залишок питання (а) HANDOFF): 429 на 2-му вікні акаунта —
    запис 1-го вікна лишається на диску, результат = {account, error, ...},
    а виклик інструмента НЕ isError (без UnexpectedToolError від SDK)."""
    cfg = make_config(tmp_path)
    client = make_client(cfg)

    async def info():
        client.known_accounts.update(one={"currencyCode": 980})
        return {"accounts": [{"id": "one", "type": "black"}], "jars": []}

    calls: list[tuple[int, int]] = []

    async def statement(account, from_ts, to_ts):
        calls.append((from_ts, to_ts))
        if len(calls) == 2:  # обрив посеред акаунта, друге вікно
            raise SafeError("RATE_LIMITED", "429 після 6 спроб")
        return [{"id": f"tx-{len(calls)}", "time": from_ts + 1, "amount": -100}]

    client.get_client_info, client.get_statement = info, statement
    result = await create_server(cfg, client=client).call_tool(
        "crawl_transactions", {"since": NOW - 62 * DAY}
    )
    assert not result.is_error, result  # SafeError не просочився до SDK-гарда
    entry = json.loads(result.content[0].text)["accounts"][0]
    assert entry["account"] == "one" and "RATE_LIMITED" in entry["error"]
    store = CacheStore(cfg.cache_dir)
    assert {r["id"] for r in store.load_account("one")} == {"tx-1"}  # чекпоінт 1-го вікна


@pytest.mark.parametrize("code", ["NOT_FOUND", "BANK_RESPONSE"])
async def test_failed_account_marked_error_not_complete(tmp_path, code):
    """P2-4: загиблий акаунт отримує lastCrawl + stopReason='error:<code>' і
    partial=True — машинне виправлення асиметрії meta.json із live-логу."""
    cfg = make_config(tmp_path)
    client = make_client(cfg)

    async def info():
        client.known_accounts.update(
            dead={"currencyCode": 980}, alive={"currencyCode": 980}
        )
        return {"accounts": [
            {"id": "dead", "type": "black"}, {"id": "alive", "type": "black"},
        ]}

    async def statement(account, from_ts, to_ts):
        if account == "dead":
            raise SafeError(code, "збій вікна")
        return [{"id": "ok", "time": from_ts + 1, "amount": 5}]

    client.get_client_info, client.get_statement = info, statement
    data = await call_tool(
        create_server(cfg, client=client),
        "crawl_transactions", {"since": str(NOW - DAY)},
    )
    by = {entry["account"]: entry for entry in data["accounts"]}
    assert by["dead"]["partial"] is True
    assert code in by["dead"]["error"] and "count" not in by["dead"]
    assert "partial" not in by["alive"]  # завершений — без прапорця

    stats = CacheStore(cfg.cache_dir).stats()
    assert stats["dead"]["stopReason"] == f"error:{code}"
    assert stats["dead"]["lastCrawl"]  # спроба зафіксована…
    assert stats["dead"]["syncedTo"] is None  # …але «завершений» — ні
    assert stats["alive"]["stopReason"] == "reached_since"
    # cache_status (machine-facing) розрізняє «завершений» й «обірваний».
    status = await call_tool(
        create_server(cfg, client=make_client(cfg)), "cache_status"
    )
    assert status["accounts"]["dead"]["stopReason"] == f"error:{code}"
    assert status["accounts"]["alive"]["stopReason"] == "reached_since"
